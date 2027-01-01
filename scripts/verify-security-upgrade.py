#!/usr/bin/env python3
"""Check a dependency-only migration preserves the news edition and reader journeys."""
from __future__ import annotations
import argparse
import functools
import http.server
import json
import pathlib
import re
import tempfile
import threading
from html.parser import HTMLParser
from urllib.parse import urlsplit

BASE = "/currentwire/"
VIEWPORTS = [(1920,1080),(1440,900),(390,844),(320,740)]


def norm(s):
    return re.sub(r"\s+", " ", s).strip()


class Fingerprint(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.body=False
        self.skip=0
        self.title_on=False
        self.title=[]
        self.text=[]
        self.links=[]
        self.meta={}
        self.feed(source)
    def handle_starttag(self, tag, attributes):
        a=dict(attributes)
        if tag=="body": self.body=True
        if tag=="title": self.title_on=True
        if tag in ("script","style"): self.skip+=1
        if tag=="meta":
            key=a.get("name") or a.get("property")
            if key in ("description","robots","og:title","og:description","og:url","twitter:card"):
                self.meta[key]=a.get("content","")
        if tag=="link" and a.get("rel")=="canonical":
            self.meta["canonical"]=a.get("href","")
        if self.body and tag=="a" and a.get("href"):
            self.links.append(a["href"])
    def handle_endtag(self, tag):
        if tag=="body": self.body=False
        if tag=="title": self.title_on=False
        if tag in ("script","style"): self.skip=max(0,self.skip-1)
    def handle_data(self,data):
        if not self.skip:
            if self.title_on: self.title.append(data)
            if self.body: self.text.append(data)
    def result(self):
        return {"title":norm(" ".join(self.title)),"text":norm(" ".join(self.text)),
                "links":self.links,"meta":self.meta}


def files(dist):
    return {p.relative_to(dist).as_posix():p for p in dist.rglob("*.html")}


def compare_static(before,after):
    old,new=files(before),files(after)
    failures=[]
    if set(old)!=set(new):
        failures.append(f"route set changed: missing={sorted(set(old)-set(new))}; added={sorted(set(new)-set(old))}")
    for name in sorted(set(old)&set(new)):
        a,b=Fingerprint(old[name].read_text()).result(),Fingerprint(new[name].read_text()).result()
        for field in ("title","text","links","meta"):
            if a[field]!=b[field]:
                failures.append(f"{name}: changed {field}")
    return len(old),len(new),failures


class Handler(http.server.SimpleHTTPRequestHandler):
    def log_message(self,*_): pass


def serve(dist,root):
    (root/BASE.strip("/")).symlink_to(dist.resolve(),target_is_directory=True)
    srv=http.server.ThreadingHTTPServer(("127.0.0.1",0),functools.partial(Handler,directory=str(root)))
    threading.Thread(target=srv.serve_forever,daemon=True).start()
    return srv,f"http://127.0.0.1:{srv.server_port}{BASE}"


def route_for(file):
    return file[:-len("index.html")] if file.endswith("index.html") else file


def view(browser,origin,route,size,output,label):
    w,h=size
    context=browser.new_context(viewport={"width":w,"height":h},device_scale_factor=1,
                                reduced_motion="reduce")
    # Block third-party loads; only compare the locally built news site.
    context.route("**/*",lambda r:r.continue_() if r.request.url.startswith(origin) else r.abort())
    page=context.new_page()
    errors=[]
    page.on("pageerror",lambda e:errors.append(str(e)))
    try:
        response=page.goto(origin+route,wait_until="domcontentloaded")
        page.evaluate("document.fonts.ready")
        result=page.evaluate("""() => ({
          title:document.title,
          headings:[...document.querySelectorAll('h1')].map(a=>a.innerText.trim()),
          overflow:Math.max(0,document.documentElement.scrollWidth-innerWidth),
          links:[...document.querySelectorAll('a[href]')].map(a=>a.getAttribute('href'))
        })""")
        result.update(http=response.status if response else None,errors=errors)
        fp=output/label/f"{route.strip('/').replace('/','__') or 'home'}-{w}.png"
        fp.parent.mkdir(parents=True,exist_ok=True)
        page.screenshot(path=str(fp),animations="disabled")
        return result
    finally:
        context.close()


def browser_compare(before,after,out):
    from playwright.sync_api import sync_playwright
    built=files(after)
    routes=["","about/"]
    for prefix in ["archive/","section/","story/"]:
        options=sorted(k for k in built if k.startswith(prefix) and k.endswith("index.html"))
        if not options: raise AssertionError(f"No {prefix} route found")
        routes.append(route_for(options[0]))
        if prefix in ["section/","story/"] and len(options)>1:
            routes.append(route_for(options[-1]))
    results,failures=[],[]
    with tempfile.TemporaryDirectory() as tmp:
        t=pathlib.Path(tmp)
        (t/"before").mkdir();(t/"after").mkdir()
        sb,ub=serve(before,t/"before");sa,ua=serve(after,t/"after")
        try:
            with sync_playwright() as p:
                browser=p.chromium.launch()
                for route in routes:
                    for size in VIEWPORTS:
                        a=view(browser,ub,route,size,out,"before")
                        b=view(browser,ua,route,size,out,"after")
                        label=f"{route or '/'} {size[0]}"
                        results.append({"route":route,"width":size[0],"before":a,"after":b})
                        if a["http"]!=200 or b["http"]!=200: failures.append(f"{label}: HTTP failure")
                        if a["title"]!=b["title"] or a["headings"]!=b["headings"] or a["links"]!=b["links"]:
                            failures.append(f"{label}: heading, title or links changed")
                        if b["overflow"]>max(1,a["overflow"]): failures.append(f"{label}: horizontal overflow increased")
                        if b["errors"]: failures.append(f"{label}: browser script error {b['errors']}")
                browser.close()
        finally:
            sb.shutdown();sa.shutdown()
    return results,failures


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--before",type=pathlib.Path,required=True)
    ap.add_argument("--after",type=pathlib.Path,required=True)
    ap.add_argument("--output",type=pathlib.Path,required=True)
    ap.add_argument("--static-only",action="store_true")
    a=ap.parse_args()
    a.output.mkdir(parents=True,exist_ok=True)
    old,new,failures=compare_static(a.before,a.after)
    rows=[]
    if not a.static_only and not failures:
        rows,visual=browser_compare(a.before,a.after,a.output)
        failures+=visual
    report={"baseline_html":old,"candidate_html":new,"responsive_pairs":len(rows),"failures":failures,"checks":rows}
    (a.output/"report.json").write_text(json.dumps(report,indent=2)+"\n")
    print(f"{old} baseline / {new} candidate HTML files, {len(rows)} viewport comparisons, {len(failures)} failures")
    if failures: raise SystemExit("\n".join(failures))


if __name__=="__main__":
    main()

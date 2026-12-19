import os, re, time, hashlib, json, tempfile, datetime
from urllib.parse import urljoin,urlsplit
from urllib.robotparser import RobotFileParser
from html.parser import HTMLParser
import requests, fitz
from google.cloud import storage
from google.api_core.exceptions import PreconditionFailed
ROOT="https://www.jra.go.jp/datafile/seiseki/report/"
UA="JRA-Historical-Research/1.0"
PAT=re.compile(r"(20\d{2})-[1-9]\d*(?:sapporo|hakodate|fukushima|niigata|tokyo|nakayama|chukyo|kyoto|hanshin|kokura)[1-9]\d*\.pdf",re.I)
class Links(HTMLParser):
    def __init__(self): super().__init__(); self.links=[]
    def handle_starttag(self,tag,attrs):
        if tag=="a": self.links.append(dict(attrs).get("href",""))
def links(year,html):
    p=Links();p.feed(html);out=set()
    for h in p.links:
        u=urljoin(ROOT+str(year)+".html",h);s=urlsplit(u);n=s.path.rsplit("/",1)[-1]
        if PAT.fullmatch(n) and n.startswith(str(year)+"-"):
            if s.scheme!="https" or s.netloc!="www.jra.go.jp" or s.path!=f"/datafile/seiseki/report/{year}/{n}" or s.query or s.fragment: raise ValueError("unexpected URL")
            out.add(u)
    if not out: raise ValueError("empty annual index")
    return sorted(out)
def main():
    b=storage.Client().bucket(os.environ["RESEARCH_BUCKET"])
    session=requests.Session();session.headers["User-Agent"]=UA
    robot=RobotFileParser()
    last=0
    def get(u,check=True):
        nonlocal last
        if check and not robot.can_fetch(UA,u): raise RuntimeError("robots denied "+u)
        time.sleep(max(0,3-(time.monotonic()-last)))
        r=session.get(u,timeout=(15,90),allow_redirects=False);last=time.monotonic()
        if r.status_code!=200: raise RuntimeError(f"HTTP {r.status_code}: {u}")
        return r.content
    robot.parse(get("https://www.jra.go.jp/robots.txt",False).decode(errors="replace").splitlines())
    def immutable(key,data,ctype,meta=None):
        blob=b.blob(key);blob.metadata=meta or {}
        try: blob.upload_from_string(data,content_type=ctype,if_generation_match=0)
        except PreconditionFailed:
            if blob.download_as_bytes()!=data: raise RuntimeError("existing object differs: "+key)
    years=range(2016,2027);total=0;done=0
    for y in years:
        raw=get(ROOT+str(y)+".html");urls=links(y,raw.decode("ascii",errors="replace"))
        digest=hashlib.sha256(raw).hexdigest()
        immutable(f"indexes/{y}/{digest}.html",raw,"text/html")
        existing={x.name:x for x in b.list_blobs(prefix=f"pdf/{y}/")}
        total+=len(urls)
        for u in urls:
            n=u.rsplit("/",1)[-1];key=f"pdf/{y}/{n}"
            if key in existing:
                x=existing[key]
                if not x.metadata or not x.metadata.get("sha256") or x.metadata.get("source")!=u: raise RuntimeError("unverified existing object "+key)
                done+=1;continue
            data=get(u)
            if len(data)<10000 or not data.startswith(b"%PDF-"): raise ValueError("invalid PDF "+u)
            with fitz.open(stream=data,filetype="pdf") as doc:
                pages=len(doc)
                if not pages: raise ValueError("empty PDF "+u)
            sha=hashlib.sha256(data).hexdigest()
            immutable(key,data,"application/pdf",{"sha256":sha,"source":u,"pages":str(pages),"collected_at":datetime.datetime.now(datetime.timezone.utc).isoformat()})
            done+=1;print("COLLECT",y,n,sha,flush=True)
        print("YEAR_COMPLETE",y,len(urls),flush=True)
    print("OFFICIAL_PDF_COLLECTION_COMPLETE",done,total,flush=True)
if __name__=="__main__": main()

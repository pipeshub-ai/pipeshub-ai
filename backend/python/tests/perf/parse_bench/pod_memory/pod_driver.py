import asyncio
import json
import logging
import os
import sys
import time
from unittest.mock import MagicMock

import psutil

MB=1<<20
logging.basicConfig(level=logging.WARNING)
def cg(f):
    try: return int(open("/sys/fs/cgroup/"+f).read())/MB
    except Exception: return -1
def stat():
    d={}
    try:
        for l in open("/sys/fs/cgroup/memory.stat"):
            k,v=l.split(); d[k]=int(v)
    except Exception: pass
    return d
def events():
    try: return dict((l.split()[0],int(l.split()[1])) for l in open("/sys/fs/cgroup/memory.events"))
    except Exception: return {}
def tree():
    me=psutil.Process(); out={}
    for p in [me]+me.children(recursive=True):
        try: out[p.pid]=(" ".join(p.cmdline())[-40:], round(p.memory_info().rss/MB))
        except Exception: pass
    return out
async def main():
    import app.parsing_main as pm
    from app.modules.parsers.parse_pool import set_resource_governor as sp
    from app.modules.parsers.pdf.docling_processor import set_resource_governor as sd
    from app.modules.parsers.pdf.pdf_rasterizer import set_resource_governor as sr
    from app.services.messaging.config import messaging_env
    from app.services.parsing.interface import ParserProvider
    from app.services.resource_governor import ResourceGovernor
    from app.services.resource_governor.probe import build_probe
    probe=build_probe()
    def reading(tag):
        s=probe.snapshot(); t=tree()
        print(json.dumps({"tag":tag,"probe_limit":round((s.mem_limit_bytes or 0)/MB),"probe_ws_raw":round((s.mem_working_set_raw_bytes or 0)/MB),"probe_src":s.source,
          "cg_current":round(cg("memory.current")),"cg_file":round(stat().get("file",0)/MB),"cg_anon":round(stat().get("anon",0)/MB),"cg_shmem":round(stat().get("shmem",0)/MB),
          "oom_kill":events().get("oom_kill"),"procs":t,"rss_sum":sum(v[1] for v in t.values())}),flush=True)
    import threading
    PK=[0]; PKST=[False]
    def _s():
        while not PKST[0]:
            v=probe.snapshot().mem_working_set_raw_bytes or 0
            PK[0]=max(PK[0],v/MB); time.sleep(0.1)
    threading.Thread(target=_s,daemon=True).start()
    lg=logging.getLogger("pd")
    reg=pm._build_registry(MagicMock(), lg)
    gov=ResourceGovernor(logger=lg, env_parse=messaging_env.env_max_concurrent_parsing, worker_count=1, reserve_embedding_cpus=False)
    task=asyncio.create_task(gov.run()); sp(gov); sd(gov); sr(gov)
    parser=reg.resolve("application/pdf","pdf",ParserProvider.DEFAULT)
    reading("parsing process up (docling running beside, models cold or warm per env)")
    seq=sys.argv[2:]
    async def one(name):
        data=open(os.path.join(sys.argv[1],name),"rb").read()
        try:
            await parser.parse(data,name,{}); return "ok"
        except Exception as e: return type(e).__name__
    for name in seq:
        if "+" in name:
            PK[0]=0; t=time.time()
            res=await asyncio.gather(*[one(n) for n in name.split("+")])
            print(f"## CONCURRENT {name} -> {res} {time.time()-t:.1f}s probe_peak_in_parse {PK[0]:.0f}",flush=True)
            reading("after "+name); continue
        data=open(os.path.join(sys.argv[1],name),"rb").read()
        ext=name.rsplit(".",1)[1]
        p=parser if ext=="pdf" else reg.resolve({"docx":"application/vnd.openxmlformats-officedocument.wordprocessingml.document","xlsx":"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}[ext],ext,ParserProvider.DEFAULT)
        pk=[0]; stop=[False]; PK[0]=0
        async def samp(pk=pk, stop=stop):
            while not stop[0]:
                pk[0]=max(pk[0],sum(v[1] for v in tree().values())); await asyncio.sleep(0.1)
        st=asyncio.create_task(samp()); t=time.time()
        try:
            await p.parse(data,name,{}); res="ok"
        except Exception as e: res=type(e).__name__+":"+str(e)[:80]
        stop[0]=True; await st
        print(f"## {name} {len(data)}B -> {res} {time.time()-t:.1f}s rss_tree_peak {pk[0]:.0f} probe_peak_in_parse {PK[0]:.0f}",flush=True)
        reading("after "+name)
    await asyncio.sleep(float(os.environ.get("IDLE_WAIT","65")))
    reading("after idle wait")
    gov.stop(); task.cancel()
if __name__ == "__main__":  # a spawned worker imports this module again
    asyncio.run(main())

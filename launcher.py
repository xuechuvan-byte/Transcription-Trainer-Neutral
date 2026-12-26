"""Windows loopback launcher with explicit process identity and no system policy changes."""
import argparse,json,os,re,subprocess,sys,time,urllib.request
from pathlib import Path
ROOT=Path(__file__).resolve().parent
FLAGS=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0

def query(pid):
    cmd=f"Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}' | Select-Object ProcessId,ParentProcessId,CreationDate,CommandLine | ConvertTo-Json -Compress"
    r=subprocess.run(["powershell.exe","-NoProfile","-Command",cmd],capture_output=True,text=True,encoding="utf-8",errors="replace",creationflags=FLAGS)
    return json.loads(r.stdout) if r.stdout.strip() else None

def listener(port):
    n=subprocess.check_output(["netstat.exe","-ano","-p","tcp"],creationflags=FLAGS).decode(errors="replace")
    for row in n.splitlines():
        p=row.split()
        if len(p)==5 and p[0]=="TCP" and p[1].endswith(":"+str(port)) and p[2] in ("0.0.0.0:0","[::]:0"):
            return int(p[-1])
    return None

def same(proc,stamp):
    return bool(proc and proc["CreationDate"]==stamp and str(ROOT/"app.py").casefold() in (proc["CommandLine"] or "").casefold())

def main():
    p=argparse.ArgumentParser()
    p.add_argument("action",choices=("start","stop","status"),nargs="?",default="start")
    p.add_argument("port",type=int,nargs="?",default=8520)
    args=p.parse_args()
    if ROOT.drive.upper()!="D:" or not 1024<=args.port<=65535:raise SystemExit("Use the D-drive project and a valid port.")
    port=args.port; url=f"http://127.0.0.1:{port}"
    runtime=ROOT/".runtime"; temp=runtime/"tmp";temp.mkdir(parents=True,exist_ok=True)
    record=runtime/f"server-{port}.json"; old=json.loads(record.read_text()) if record.exists() else None
    owner=listener(port)
    active=query(old["pid"]) if old else None
    child=query(owner) if owner else None
    verified=bool(old and same(active,old["created"]) and child and
                  (owner==old["pid"] or child["ParentProcessId"]==old["pid"] and
                   str(ROOT/"app.py").casefold() in (child["CommandLine"] or "").casefold()))
    if args.action=="status":
        print(url if verified else "No verified project listener.");return
    if args.action=="stop":
        if not verified:raise SystemExit("No matching project process. Nothing stopped.")
        if owner!=old["pid"]:os.kill(owner,15)
        if same(query(old["pid"]),old["created"]):os.kill(old["pid"],15)
        print("Stopped the verified project listener only.");return
    if owner:
        if verified:print("Already running:",url);return
        raise SystemExit("Occupied by an unverified process; nothing stopped.")
    logs=ROOT/"logs";logs.mkdir(exist_ok=True)
    env=dict(os.environ,TEMP=str(temp),TMP=str(temp),PYTHONUTF8="1",PYTHONDONTWRITEBYTECODE="1",STREAMLIT_BROWSER_GATHER_USAGE_STATS="false")
    with (logs/f"server-{port}.log").open("ab") as out,(logs/f"server-{port}.stderr.log").open("ab") as err:
        child_proc=subprocess.Popen([sys.executable,"-B","-m","streamlit","run",str(ROOT/"app.py"),"--server.address=127.0.0.1",
          f"--server.port={port}"],cwd=ROOT,env=env,stdout=out,stderr=err,stdin=subprocess.DEVNULL,creationflags=subprocess.DETACHED_PROCESS|subprocess.CREATE_NEW_PROCESS_GROUP)
    proc=query(child_proc.pid)
    if not proc:raise SystemExit("Launch failed; inspect logs.")
    record.write_text(json.dumps(dict(pid=child_proc.pid,created=proc["CreationDate"])),encoding="utf-8")
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for _ in range(35):
        if child_proc.poll() is not None:break
        try:
            with opener.open(url+"/_stcore/health",timeout=1) as response:
                if response.read().strip()==b"ok":
                    pid=listener(port); lp=query(pid) if pid else None
                    if lp and (pid==child_proc.pid or lp["ParentProcessId"]==child_proc.pid):
                        print(url);return
        except OSError:pass
        time.sleep(.3)
    raise SystemExit("No verified health response; inspect logs.")
if __name__=="__main__":main()
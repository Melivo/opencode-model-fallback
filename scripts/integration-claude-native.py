#!/usr/bin/env python3
"""Run the private native Claude retry fixture on a fingerprinted Desktop host."""
import argparse
import base64
import hashlib
import http.server
import json
import os
from pathlib import Path
import socket
import secrets
import shutil
import subprocess
import threading
import tempfile
import time
import urllib.parse
import urllib.request

repo = Path(__file__).resolve().parents[1]
stub = Path(__file__).with_name("claude-native-sdk-stub.mjs")
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--manifest", type=Path, required=True)
parser.add_argument("--plugin-root", type=Path, required=True)
parser.add_argument("--plugin-ref", required=True)
parser.add_argument("--scratch-root", type=Path, required=True)
parser.add_argument("--expect", required=True, choices=("no-switch","switch"))
parser.add_argument("--inside", type=Path, help=argparse.SUPPRESS)
parser.add_argument("--limit", choices=("weekly","hour"), default="weekly", help=argparse.SUPPRESS)
args = parser.parse_args()
scratch = args.scratch_root.resolve(strict=True)
manifest_path = args.manifest.resolve(strict=True)
subject = args.plugin_root.resolve(strict=True)
assert scratch.is_relative_to(Path("/tmp/opencode")) and scratch != Path("/tmp/opencode")
assert scratch.stat().st_mode & 0o077 == 0 and manifest_path.is_relative_to(scratch)
assert subject.is_relative_to(scratch)
manifest = json.loads(manifest_path.read_text())
host = manifest["host"]

def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def git(*argv):
    return subprocess.check_output(["git","-C",str(repo),*argv])

def source_files():
    return sorted(["package.json","server.js",*(p.decode() for p in git("ls-files","-z","src").split(b"\0") if p and p.endswith(b".ts"))])

def source_hash(directory):
    return hashlib.sha256(json.dumps({p:sha(directory/p) for p in source_files()},sort_keys=True).encode()).hexdigest()

if args.inside is None:
    assert not scratch.is_relative_to(repo)
    assert set(manifest["fixture"]) == {str(Path(__file__).resolve()),str(stub)}
    for path,digest in {**manifest["fixture"],**host["files"]}.items():
        assert sha(Path(path)) == digest, path
    assert {host[k] for k in ("serve","consumer","sdk","executable")} <= host["files"].keys()
    assert (subject/"dist/server.js").resolve().is_relative_to(subject)
    baseline = manifest["baseline"]
    if args.expect == "no-switch":
        assert args.plugin_ref == baseline["ref"] and git("rev-parse",args.plugin_ref).decode().strip() == args.plugin_ref
        for p in source_files():
            assert (subject/p).read_bytes() == git("show",f"{args.plugin_ref}:{p}"), p
        assert sha(subject/"dist/server.js") == baseline["bundle"]
    else:
        assert args.plugin_ref == "worktree:"+source_hash(repo) == "worktree:"+source_hash(subject)
    # Rebuild the native entry from the bound source and compare the actual
    # package bytes; neither a directory nor npm version proves identity.
    root = Path(tempfile.mkdtemp(prefix=f"{args.expect}-",dir=scratch))
    runner = root/Path(__file__).name
    shutil.copyfile(__file__,runner)
    shutil.copyfile(stub,root/stub.name)
    rebuilt = root/"rebuilt.mjs"
    subprocess.run(["bun","build","src/v2.ts","--outfile",str(rebuilt),"--target","node","--format","esm","--external","@opencode/plugin"],
                   cwd=subject, env={**os.environ,"TMPDIR":str(root)},check=True)
    assert sha(rebuilt) == sha(subject/"dist/server.js")
    assert sha(subject/"package.json") == (baseline["package"] if args.expect=="no-switch" else sha(repo/"package.json"))
    for limit in ("weekly","hour"):
        case = root/limit
        for path in ("project","config/opencode","tmp","home"):
            (case/path).mkdir(parents=True)
        subprocess.run([
            "bwrap","--unshare-net","--unshare-pid","--unshare-ipc","--die-with-parent","--ro-bind","/","/",
            "--tmpfs",str(Path.home()),"--tmpfs","/run","--proc","/proc","--bind",str(scratch),str(scratch),
            "--cap-add","CAP_NET_ADMIN","--chdir",str(case/"project"),"--","/bin/sh","-ec",
            'ip link set lo up; exec env -i PATH=/usr/bin:/bin /usr/bin/python3 "$@"',"sh",
            str(runner),"--manifest",str(manifest_path),"--plugin-root",str(subject),
            "--plugin-ref",args.plugin_ref,"--scratch-root",str(scratch),"--expect",args.expect,
            "--inside",str(case),"--limit",limit,
        ],check=True)
    print(f"evidence: {root}; manifest={sha(manifest_path)}; plugin={sha(subject/'dist/server.js')}")
    raise SystemExit(0)

root = args.inside.resolve(strict=True)
assert root.is_relative_to(scratch)
project = Path.cwd()
assert project.parent == root
assert {name for _, name in socket.if_nameindex()} == {"lo"}
assert len(Path("/proc/net/route").read_text().splitlines()) == 1
events = root / "observer.jsonl"
sdk_events = root / "sdk.jsonl"
log = root / "server.log"
for path in (events, sdk_events):
    path.write_text("")

calls = []
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            assert self.path == "/isolation"
            gate()
            self.send_response(200)
        except Exception as exc:
            print("prompt isolation rejected:", repr(exc), flush=True)
            self.send_response(500)
        self.end_headers()

    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = body["model"]
        calls.append({"model":model, "variant":body.get("fixture_variant")})
        if model == "parent" and not any(m["role"] == "tool" for m in body["messages"]):
            delta = {"tool_calls":[{"index":0,"id":"fixture_child_job","type":"function","function":{"name":"subagent","arguments":json.dumps({"agent":role,"description":"fixture child","prompt":"LOCAL CHILD ONLY"})}}]}
        else:
            delta = {"content":"PARENT_OK" if model == "parent" else "CHILD_OK"}
        frames = [{"id":"fixture","object":"chat.completion.chunk","created":0,"model":model,"choices":[{"index":0,"delta":{"role":"assistant",**delta},"finish_reason":None}]},
                  {"id":"fixture","object":"chat.completion.chunk","created":0,"model":model,"choices":[{"index":0,"delta":{},"finish_reason":"tool_calls" if "tool_calls" in delta else "stop"}]}]
        payload = ("".join("data: "+json.dumps(f)+"\n\n" for f in frames)+"data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.send_header("Content-Length",str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

listener = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=listener.serve_forever, daemon=True).start()
fixture_url = f"http://127.0.0.1:{listener.server_port}"
role = "research-explorer"
allowed = {"fixture-local":{"parent","backup"}, "claude-agent":{"opus"}}
expected = {"fixture.before","fixture.after","smart-coders.model-fallback.v2-local"}
for when in ("before","after"):
    directory = root / when
    directory.mkdir(exist_ok=True)
    (directory/"package.json").write_text(json.dumps({"type":"module","name":f"fixture-{when}"}))
    code = """
import { appendFileSync } from "node:fs";
const record = (kind, value) => appendFileSync(EVENTS, JSON.stringify({kind,...value})+"\\n");
export default {id:"fixture.WHEN",async setup(ctx) {
  if ("WHEN" === "before") {
    await ctx.provider.transform(editor => {
      for (const p of editor.list()) {
        const id=p.provider.id;
        if (!Object.hasOwn(ALLOWED,id)) editor.remove(id);
        else for (const mid of p.models.keys()) if (!ALLOWED[id].includes(mid)) editor.models.remove(id,mid);
      }
    });
    await ctx.session.hook("prompt", async ({sessionID,messageID}) => {
      const r=await fetch(URL+"/isolation"); if(!r.ok)throw Error("isolation failed");
      record("prompt",{sessionID,messageID});
    });
    await ctx.session.hook("model.request", ({kind,sessionID,agent,model}) => {
      if (!ALLOWED[model.providerID]?.includes(model.id)) throw Error("unexpected model");
      record("request",{requestKind:kind,sessionID,agent,model});
    });
    await ctx.session.hook("http.request", ({request}) => {
      if (!request.url.startsWith(URL+"/v1/")) throw Error("nonlocal HTTP blocked");
    });
  }
  await ctx.session.hook("retry", async event => {
    const {sessionID,agent,model,attempt,error,decision}=event;
    record("retry-WHEN",{sessionID,agent,model,attempt,error,decision,session:await ctx.session.get({sessionID})});
  });
}};
""".replace("WHEN",when).replace("EVENTS",json.dumps(str(events))).replace("URL",json.dumps(fixture_url)).replace("ALLOWED",json.dumps({k:sorted(v) for k,v in allowed.items()}))
    (directory/"server.js").write_text(code)

start = "claude-agent/opus#low"
backup = "fixture-local/backup#low"
native = "@opencode/ai/providers/openai-compatible"
claude = "aisdk:@opencode/claude-agent"
def model(name, **kwargs):
    return {"name":name,"capabilities":{"tools":True},"limit":{"context":200000,"output":1024},**kwargs}

cfg = root / "config/opencode/opencode.json"
cfg.write_text(json.dumps({
    "plugins":[{"package":str(root/"before")},{"package":str(subject),"options":{"config":{"version":2,"cooldownMs":300000,"maxCycles":5,"agents":{role:{"chain":[{"model":start},{"model":backup}]}}}}},{"package":str(root/"after")}],
    "agents":{"fixture-parent":{"mode":"primary","model":"fixture-local/parent","permissions":[{"action":"*","resource":"*","effect":"deny"},{"action":"subagent","resource":"*","effect":"allow"}]},role:{"mode":"subagent","model":start,"permissions":[{"action":"*","resource":"*","effect":"deny"}]}},
    "providers":{"fixture-local":{"name":"Loopback only","package":native,"settings":{"baseURL":fixture_url+"/v1"},"models":{"parent":model("Parent"),"backup":model("Backup",variants=[{"id":"low","body":{"fixture_variant":"low"}}])}},
                 "claude-agent":{"name":"Claude Agent fixture","package":claude,"settings":{"baseURL":fixture_url+"/v1"},"models":{"opus":model("Fixture Claude",variants=[{"id":"low","settings":{"effort":"low"}}])}}}
}))
bindir = root / "bin"
bindir.mkdir(exist_ok=True)
fake = bindir / "claude"
fake.write_text("#!/bin/sh\nexit 99\n")
fake.chmod(0o700)
env = {"PATH":f"{bindir}:/usr/bin", "HOME":str(root/"home"), "TMPDIR":str(root/"tmp"),
       "ELECTRON_RUN_AS_NODE":"1","OPENCODE_CONFIG_PROJECT_DISABLE":"true","OPENCODE_DISABLE_PROJECT_CONFIG":"1",
       "OPENCODE_TEST_HOME":str(root/"home"),"OPENCODE_CONFIG_DIR":str(cfg.parent),
       "OPENCODE_DISABLE_MODELS_FETCH":"1","OPENCODE_CLAUDE_PATH":str(fake),
       "FIXTURE_SDK_EVENTS":str(sdk_events),"FIXTURE_LIMIT":args.limit,
       "FIXTURE_SERVE":host["serve"],"FIXTURE_CONSUMER":host["consumer"],"FIXTURE_SDK":host["sdk"],
       "FIXTURE_SUBJECT":str(subject/"dist/server.js")}
env["OPENCODE_PASSWORD"] = secrets.token_urlsafe(24)
authorization = "Basic "+base64.b64encode(("opencode:"+env["OPENCODE_PASSWORD"]).encode()).decode()
for name in ("CONFIG","DATA","CACHE","STATE"):
    env["XDG_"+name+"_HOME"] = str(root/name.lower())
with socket.socket() as s:
    s.bind(("127.0.0.1",0))
    port = s.getsockname()[1]
url = f"http://127.0.0.1:{port}"
location = "?"+urllib.parse.urlencode({"location[directory]":str(project)})
def api(path, data=None, timeout=10):
    req = urllib.request.Request(url+path, data=json.dumps(data).encode() if data is not None else None, headers={"Content-Type":"application/json","Authorization":authorization})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = response.read()
            return json.loads(payload) if payload else None
    except urllib.error.HTTPError as exc:
        if path == "/api/info" and exc.code == 503:
            raise urllib.error.URLError("booting") from exc
        raise RuntimeError((path, exc.code, exc.read().decode())) from exc

gates = []
def gate():
    assert {name for _, name in socket.if_nameindex()} == {"lo"}
    assert len(Path("/proc/net/route").read_text().splitlines()) == 1
    assert os.readlink("/proc/self/ns/net") == os.readlink(f"/proc/{proc.pid}/ns/net")
    procenv = dict(x.split("=",1) for x in Path(f"/proc/{proc.pid}/environ").read_text().split("\0") if x)
    assert procenv == env
    sources = api("/api/config"+location)
    assert all(not s.get("path") or Path(s["path"]).is_relative_to(root) for s in sources),sources
    assert any(x.get("path")==str(cfg) for x in sources),sources
    plugins = api("/api/plugin"+location)["data"]
    externals = [p for p in plugins if p["source"]["type"]!="builtin"]
    assert {p["id"] for p in externals} == expected and all(p["state"]["status"]=="active" for p in externals),externals
    assert any(p["id"]=="smart-coders.model-fallback.v2-local" and str(subject) in json.dumps(p["source"]) for p in externals),externals
    models = api("/api/model"+location)["data"]
    assert {(m["providerID"],m["id"]) for m in models} == {(p,m) for p,entries in allowed.items() for m in entries},models
    assert all(m["settings"]["baseURL"] == fixture_url+"/v1" for m in models),models
    assert all(m["package"] in {native,claude} for m in models),models
    assert {v["id"] for m in models if m["id"]=="backup" for v in m["variants"]} >= {"low"}
    assert {v["id"] for m in models if m["id"]=="opus" for v in m["variants"]} >= {"low"}
    assert not list(project.iterdir()),list(project.iterdir())
    gates.append({"sources":sources,"plugins":externals,"models":[{k:m[k] for k in ("id","providerID","package","settings","variants")} for m in models],"environment_keys":sorted(env),"namespace":os.readlink("/proc/self/ns/net")})

with log.open("w") as output:
    proc = subprocess.Popen([host["executable"],str(stub),"serve","--hostname","127.0.0.1","--port",str(port)],cwd=project,env=env,stdout=output,stderr=output)
    try:
        for _ in range(200):
            try:
                info = api("/api/info",timeout=0.5)
                break
            except (urllib.error.URLError,TimeoutError):
                if proc.poll() is not None: raise RuntimeError("private host exited")
                time.sleep(0.05)
        else: raise RuntimeError("private host not ready")
        assert info["version"]==host["version"] and info["pid"]==proc.pid,info
        assert os.path.samefile(f"/proc/{proc.pid}/exe",host["executable"])
        for _ in range(100):
            plugins = api("/api/plugin"+location)["data"]
            externals = [p for p in plugins if p["source"]["type"]!="builtin"]
            if any(p["state"]["status"]=="error" for p in externals):
                raise RuntimeError(externals)
            if {p["id"] for p in externals}==expected and all(p["state"]["status"]=="active" for p in externals):
                break
            time.sleep(.1)
        else: raise RuntimeError(("plugins not loaded",plugins))
        assert any(p["id"]=="opencode.provider.claude-agent" and p["state"]["status"]=="active" for p in plugins),plugins
        api("/api/integration/claude-agent/connect/external"+location, {"methodID":"claude-login"})
        agents = api("/api/agent"+location)["data"]
        active_agent = next(a for a in agents if a["id"]==role)
        start_ref = {"providerID":"claude-agent","id":"opus","variant":"low"}
        backup_ref = {"providerID":"fixture-local","id":"backup","variant":"low"}
        parent_ref = {"providerID":"fixture-local","id":"parent","variant":"default"}
        assert active_agent["mode"] == "subagent" and active_agent["model"] == start_ref
        gate()
        parent = api("/api/session",{"location":{"directory":str(project)},"title":"Local fixture","agent":"fixture-parent","model":{"providerID":"fixture-local","id":"parent"}})["data"]["id"]
        api(f"/api/session/{parent}/prompt",{"text":"LOCAL PARENT ONLY"})
        api(f"/api/experimental/session/{parent}/wait",{},timeout=70)
        sessions = api("/api/session")["data"]
        child, = [s for s in sessions if s.get("parentID")==parent]
        api(f"/api/experimental/session/{child['id']}/wait",{},timeout=20)
        api(f"/api/experimental/session/{parent}/wait",{},timeout=20)
        sessions = api("/api/session")["data"]
        child, = [s for s in sessions if s.get("parentID")==parent]
        parent_messages = api(f"/api/session/{parent}/message")["data"]
        child_messages = api(f"/api/session/{child['id']}/message")["data"]
        assert len(gates)==3
        parent_session = next(s for s in sessions if s["id"]==parent)
        (root/"observed.json").write_text(json.dumps({"manifest":sha(manifest_path),"pluginRef":args.plugin_ref,"host":info,"gates":gates,"calls":calls,"parent":parent_session,"child":child,"parentMessages":parent_messages,"childMessages":child_messages},indent=2))
        identity = child["id"]
        activity = [json.loads(line) for line in events.read_text().splitlines()]
        sdk_activity = [json.loads(line) for line in sdk_events.read_text().splitlines()]
        assert any(e["kind"]=="loaded-plugin" and e["sha256"]==sha(subject/"dist/server.js") for e in sdk_activity)
        assert any(e["kind"]=="native-sdk-import" for e in sdk_activity)
        injected, = [e for e in sdk_activity if e["kind"]=="limit"]
        assert (injected["model"],injected["effort"],injected["limit"]) == ("opus","low",args.limit),injected
        assert sorted(e["sessionID"] for e in activity if e["kind"]=="prompt")==sorted([parent,identity])
        before, after = [e for e in activity if e["kind"].startswith("retry-")]
        word = "weekly" if args.limit=="weekly" else "5-hour"
        error = {"type":"provider.unknown","message":f"You've hit your {word} limit · resets Dec 2, 3pm (Europe/Berlin) Resets at 2026-12-02T14:00:00.000Z."}
        for e in (before,after):
            assert (e["sessionID"],e["agent"],e["model"],e["attempt"],e["error"])==(identity,role,start_ref,2,error),e
            assert e["session"]["parentID"]==parent and e["session"]["agent"]==role,e
        assert before["kind"]=="retry-before" and before["decision"]=={"retry":False} and before["session"]["model"]==start_ref
        assert after["kind"]=="retry-after"
        switch = args.expect=="switch" or args.limit=="hour"
        final_ref = backup_ref if switch else start_ref
        assert after["session"]["model"]==final_ref
        assert after["decision"]==({"retry":True,"delay":0} if switch else {"retry":False})
        requests = [e for e in activity if e["kind"]=="request" and e["requestKind"]=="primary"]
        assert [e["model"] for e in requests if e["sessionID"]==identity]==([start_ref,backup_ref] if switch else [start_ref])
        parent_requests = [e["model"] for e in requests if e["sessionID"]==parent]
        assert parent_requests and all(m==parent_ref for m in parent_requests),parent_requests
        assert parent_session["model"]==parent_ref and child["agent"]==role and child["model"]==final_ref
        assert child["outcome"]==("succeeded" if switch else "failed")
        job, = [p for m in parent_messages for p in m.get("content",[]) if isinstance(p,dict) and p.get("name")=="subagent"]
        assert job["id"]=="fixture_child_job" and job["state"]["input"]["agent"]==role and job["state"]["metadata"]["sessionID"]==identity
        assert [r["variant"] for r in calls if r["model"]=="backup"]==(["low"] if switch else [])
        assert ("CHILD_OK" in json.dumps(child_messages))==switch
        print(json.dumps({"limit":args.limit,"retry":after["decision"],"parent":parent,"child":identity,"job":job["id"],
                          "role":role,"outcome":child["outcome"],"model":final_ref,"promptsVerified":len(gates)}))
    finally:
        proc.terminate()
        try: proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

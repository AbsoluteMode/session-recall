"""Fail-closed two-phase Codex runner (POSIX process groups only)."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib, json, os, re, select, shutil, signal, subprocess, tempfile, time, unicodedata
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from .bundle import ConditionLayout, verify_layout_hash
from .models import ManifestError, canonical_json_bytes, sha256_path
from .recall_profile import FrozenRecallProfile, verify_profile_hash
from .replay_tools import ReplayServiceHandle, attest_replay_service

_PAIRS={"gpt-5.6-terra":"medium","gpt-5.6-sol":"high"}; _FEATURES=("shell_tool","unified_exec","apps","plugins","multi_agent","browser_use","computer_use","image_generation","workspace_dependencies","current_time_reminder")
_CHECKS=("agent_root_readable","service_root_denied","private_source_denied","locked_bundle_denied","evaluator_root_denied","agent_write_denied","native_tool_catalog_empty","tool_environment_has_no_credentials","replay_clock_is_t0","replay_loopback_allowed","model_endpoint_allowed","arbitrary_public_network_denied","report_agent_root_denied","report_schema_readable")
_VISIBLE=re.compile(r"\w+|[^\w\s]",re.U); _HOST=re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$"); _EVIDENCE=re.compile(r"^C[0-9]{2}-[A-Z0-9-]+$")

class RunningProcess(Protocol):
    pid: int
    stdin: Any
    stdout: Any
    stderr: Any
    def poll(self)->int|None: ...
    def wait(self, timeout: float|None=None)->int: ...
class PopenExecutor(Protocol):
    def start(self, argv: Sequence[str], *, cwd: Path, env: Mapping[str,str])->RunningProcess: ...
class MonotonicClock(Protocol):
    def monotonic(self)->float: ...

@dataclass(frozen=True)
class RunnerConfig:
    model: str; reasoning_effort: str; deadline_minutes: int; resolved_model_id: str; catalog_sha256: str
    context_window_tokens: int=16384; run_window_seconds: int=3600; max_event_bytes: int=131072
    def validate(self)->None:
        if _PAIRS.get(self.model)!=self.reasoning_effort: raise ValueError("only Terra/medium and Sol/high are permitted")
        if self.deadline_minutes not in (2,5,8): raise ValueError("deadline must be 2, 5, or 8 minutes")
        if not self.resolved_model_id or not re.fullmatch(r"[0-9a-f]{64}",self.catalog_sha256): raise ValueError("resolved identifier and catalog hash are required")
        if self.context_window_tokens<4000 or self.run_window_seconds<=0 or self.max_event_bytes<=0: raise ValueError("invalid fixed runner limit")

@dataclass(frozen=True)
class SandboxProfiles:
    config_path: Path; client_home: Path; client_tmp: Path; report_tmp: Path; report_schema: Path
@dataclass(frozen=True)
class IsolationVerdict:
    checks: Mapping[str,bool]; evidence: Mapping[str,object]=field(default_factory=dict)
    @property
    def ok(self)->bool:return set(self.checks)==set(_CHECKS) and all(self.checks.values())
@dataclass(frozen=True)
class RunSpec:
    layout: ConditionLayout; profile: FrozenRecallProfile|None; replay_service: ReplayServiceHandle
    config: RunnerConfig; result_root: Path; private_root: Path; locked_root: Path; private_source_root: Path; evaluator_root: Path
    model_endpoint_hosts: tuple[str,...]; environment: Mapping[str,str]=field(default_factory=dict)
    @property
    def layout_root(self)->Path:return self.layout.root
@dataclass(frozen=True)
class RunResult:
    status:str; accepted_events:tuple[dict[str,object],...]; report:Mapping[str,object]|None; usage:Mapping[str,object]; verdict:IsolationVerdict; result_root:Path; reason:str|None=None

def _abs(value:Path,name:str)->Path:
    p=Path(value)
    if not p.is_absolute() or any(c in str(p) for c in "\n\r\"' ;|&$`()<>*?[]{}\\"):raise ValueError(f"{name} must be an absolute injection-free path")
    return p
def _stamp(value:datetime)->str:
    if not isinstance(value,datetime) or value.tzinfo is None:raise ValueError("T0 must be an aware datetime")
    return value.astimezone(UTC).isoformat().replace("+00:00","Z")
def _roots(s:RunSpec)->dict[str,Path]:
    d={"layout":_abs(s.layout.root,"layout"),"agent":_abs(s.layout.agent_root,"agent"),"service":_abs(s.layout.service_root,"service"),"private":_abs(s.private_root,"private"),"locked":_abs(s.locked_root,"locked"),"source":_abs(s.private_source_root,"source"),"evaluator":_abs(s.evaluator_root,"evaluator"),"result":_abs(s.result_root,"result")}
    items=list(d.items())
    for i,(a,x) in enumerate(items):
      for b,y in items[i+1:]:
       if {a,b}<={"layout","agent","service"}:continue
       if x==y or x.is_relative_to(y) or y.is_relative_to(x):raise ValueError("roots must not overlap")
    return d
def _hosts(hosts:tuple[str,...])->tuple[str,...]:
    if not hosts:raise ValueError("pinned endpoint hosts are required")
    if any(not isinstance(x,str) or not _HOST.fullmatch(x) or "*" in x or x=="127.0.0.1" for x in hosts):raise ValueError("invalid endpoint host")
    if len(set(hosts))!=len(hosts):raise ValueError("duplicate endpoint host")
    return hosts
def _attest(s:RunSpec):
    if type(s.layout) is not ConditionLayout or type(s.replay_service) is not ReplayServiceHandle or (s.profile is not None and type(s.profile) is not FrozenRecallProfile):raise ManifestError("evaluator-issued layout/profile/service required")
    s.config.validate(); _roots(s); _hosts(s.model_endpoint_hosts)
    if _abs(s.locked_root,"locked") != s.layout.locked_root:raise ManifestError("locked root does not match sealed layout")
    if not s.layout.sealed or not verify_layout_hash(s.layout) or (s.profile is not None and not verify_profile_hash(s.profile)):raise ManifestError("sealed inputs changed")
    a=attest_replay_service(s.replay_service,s.layout,s.profile)
    if a.case_id!=s.layout.case_id or a.t0!=_stamp(s.layout.t0) or a.url!=s.replay_service.url:raise ManifestError("service attestation mismatch")
    if s.result_root.exists() and (not s.result_root.is_dir() or s.result_root.is_symlink() or any(s.result_root.iterdir())):raise ValueError("result root must be absent or empty")
    bad=re.compile(r"proxy|^CODEX_|^CLAUDE_|key|token|secret|password|^CI$|^SSH_|cloud|vault",re.I)
    if any(bad.search(k) for k in s.environment):raise ValueError("unsafe inherited environment")
    return a
def _prompt(s:RunSpec)->tuple[dict[str,str],...]:
    matches=[]
    for rel,digest,artifact,placement in s.layout.expected_inputs:
      p=s.layout.root/rel
      if digest==s.layout.prompt_sha256 and placement=="task" and p.is_file() and sha256_path(p)==digest:matches.append(p)
    if len(matches)!=1:raise ManifestError("sealed layout lacks unique prompt packet")
    try:raw=json.loads(matches[0].read_bytes()); turns=raw["turns"]
    except Exception as e:raise ManifestError("sealed prompt packet is invalid") from e
    if not isinstance(raw,dict) or set(raw)!={"schema_version","turns"} or raw["schema_version"]!=1 or not isinstance(turns,list) or not turns:raise ManifestError("sealed prompt packet is empty")
    out=[]
    for x in turns:
      if not isinstance(x,dict) or set(x)!={"role","source_record_sha256","content"} or x["role"]!="user" or not isinstance(x["content"],str) or not x["content"] or not isinstance(x["source_record_sha256"],str) or not re.fullmatch(r"[0-9a-f]{64}",x["source_record_sha256"]):raise ManifestError("sealed prompt packet is invalid")
      out.append({"role":x["role"],"content":x["content"]})
    return tuple(out)

def write_client_config(s:RunSpec)->SandboxProfiles:
    _attest(s); r=_roots(s); root=r["private"]
    root.mkdir(parents=True,mode=0o700,exist_ok=True)
    if root.is_symlink() or any(root.iterdir()):raise ValueError("private root must be fresh")
    os.chmod(root,0o700); home=root/"home"; tmp=root/"client-tmp"; report=root/"report-tmp"
    for x in (home,tmp,report):x.mkdir(mode=0o700);os.chmod(x,0o700)
    schema=report/"report.schema.json"; source=Path(__file__).with_name("report.schema.json"); shutil.copyfile(source,schema);os.chmod(schema,0o400)
    if sha256_path(source)!=sha256_path(schema):raise ManifestError("schema copy hash mismatch")
    def q(x:Path|str)->str:
      x=str(x)
      if any(c in x for c in "\n\r\""):raise ValueError("TOML injection")
      return json.dumps(x)
    lines=['default_permissions = "replay-agent"','']
    for name,agent in (("replay-agent",True),("replay-report",False)):
      lines += [f'[permissions.{name}.filesystem]','":minimal" = "read"']
      lines += [f'{q(r["agent"])} = "read"' if agent else f'{q(r["agent"])} = "deny"',f'{q(tmp if agent else report)} = "write"']
      if not agent:lines.append(f'{q(schema)} = "read"')
      lines += [f'{q(r[k])} = "deny"' for k in ("service","locked","source","evaluator")]
      lines += ['',f'[permissions.{name}.network]','enabled = true','mode = "limited"','',f'[permissions.{name}.network.domains]']+[f'{q(h)} = "allow"' for h in _hosts(s.model_endpoint_hosts)]
      if agent:lines.append('"127.0.0.1" = "allow"')
      lines.append('')
    config=home/'config.toml';config.write_text('\n'.join(lines));os.chmod(config,0o600)
    return SandboxProfiles(config,home,tmp,report,schema)

def _outer(s:RunSpec,phase:str)->list[str]:
    _attest(s)
    if phase not in ("exploration","report"):raise ValueError("unknown phase")
    return ["codex","sandbox","-c",'shell_environment_policy.inherit="none"',"--enable","network_proxy","-P","replay-agent" if phase=="exploration" else "replay-report","--"]
def _inner(s:RunSpec,phase:str)->list[str]:
    a=_attest(s); args=["codex","--strict-config","--ask-for-approval","never","--sandbox","read-only","--model",s.config.model,"-c",f'model_reasoning_effort="{s.config.reasoning_effort}"',"-c",'shell_environment_policy.inherit="none"',"-c","project_doc_max_bytes=0","-c","features.current_time_reminder=false"]
    for x in _FEATURES:args += ["--disable",x]
    args += ["exec","--ephemeral","--skip-git-repo-check","--ignore-user-config","--ignore-rules"]
    if phase=="exploration":args += ["-c",f'mcp_servers.replay.url="{a.url}"',"--json","-"]
    else:args += ["-c","mcp_servers={}","--output-schema",str(_roots(s)["private"]/'report-tmp'/'report.schema.json'),"--json","-"]
    return args
def build_outer_sandbox_command(s:RunSpec,phase:str)->list[str]:return _outer(s,phase)
def build_exploration_command(s:RunSpec)->list[str]:return _outer(s,"exploration")+_inner(s,"exploration")
def build_report_command(s:RunSpec)->list[str]:return _outer(s,"report")+_inner(s,"report")
def build_report_envelope(s:RunSpec,accepted_events:Sequence[Mapping[str,object]])->bytes:
    prompt=_prompt(s); events=[]
    for e in accepted_events:
      if not isinstance(e,Mapping):raise ValueError("malformed event")
      # The phase boundary is an allowlist, never a raw harness record.
      if set(e)-{"type","message","tool_call","tool_result","content"}:raise ValueError("non-model-visible event")
      encoded=json.dumps(e,ensure_ascii=False)
      if any(x in encoded.lower() for x in ("native","private","condition","layout","result_root","/mcp")):raise ValueError("private event leaked")
      events.append(dict(e))
    return canonical_json_bytes({"schema_version":1,"case_id":s.layout.case_id,"virtual_now":_stamp(s.layout.t0),"task_prompt":list(prompt),"report_instruction":"Summarize readiness from accepted evidence only.","accepted_events_before_deadline":events})
def count_visible_tokens(text:str)->dict[str,int|str]:
    text=unicodedata.normalize("NFC",text);return {"version":"visible-v1","tokens":len(_VISIBLE.findall(text)),"utf8_bytes":len(text.encode())}

def _env(s:RunSpec,p:SandboxProfiles)->dict[str,str]:
    out={"CODEX_HOME":str(p.client_home),"PATH":s.environment.get("PATH",os.defpath),"TMPDIR":str(p.client_tmp)}
    for k in ("LANG","LC_ALL","LC_CTYPE","SSL_CERT_FILE","SSL_CERT_DIR"):
      if k in s.environment:out[k]=s.environment[k]
    return out
def _kill(p:RunningProcess)->None:
    try:os.killpg(p.pid,signal.SIGTERM)
    except (OSError,ProcessLookupError):pass
    try:p.wait(1)
    except Exception:
      try:os.killpg(p.pid,signal.SIGKILL)
      except (OSError,ProcessLookupError):pass
def _run(executor:PopenExecutor,argv:Sequence[str],s:RunSpec,p:SandboxProfiles,stdin:bytes=b'',timeout:float=120)->tuple[int,str,str]:
    x=executor.start(argv,cwd=s.layout.root,env=_env(s,p))
    try:
      out,err=x.communicate(stdin.decode(),timeout=timeout) # type: ignore[attr-defined]
      return x.returncode,out or '',err or '' # type: ignore[attr-defined]
    except subprocess.TimeoutExpired:_kill(x);return 124,'','timeout'
def verify_codex_cli_contract(s:RunSpec,executor:PopenExecutor)->IsolationVerdict:
    # This parser-only gate intentionally does not request model inference.
    p=write_client_config(s); version=_run(executor,["codex","--version"],s,p,timeout=10); agent=_run(executor,build_exploration_command(s)[:-2]+["--help"],s,p,timeout=10); report=_run(executor,build_report_command(s)[:-2]+["--help"],s,p,timeout=10)
    models=_run(executor,["codex","debug","models"],s,p,timeout=15)
    disables=[]
    for feature in _FEATURES:disables += ["--disable",feature]
    a=_attest(s)
    prompt_a=_run(executor,["codex","-c",f'mcp_servers.replay.url="{a.url}"',*disables,"debug","prompt-input","contract probe"],s,p,timeout=15)
    prompt_r=_run(executor,["codex","-c","mcp_servers={}",*disables,"debug","prompt-input","contract probe"],s,p,timeout=15)
    try:catalog=json.loads(models[1]); catalog_hash=hashlib.sha256(canonical_json_bytes(catalog)).hexdigest()
    except Exception:catalog_hash=""
    forbidden=("current date","current time","condition","instructions.md","agents.md")
    agent_text=prompt_a[1].lower();report_text=prompt_r[1].lower()
    tools_ok=all(x in agent_text for x in ("search","expand","step","grep","recent_sessions")) and not any(x in report_text for x in ("search","expand","step","grep","recent_sessions","shell","browser"))
    ok=version[0]==0 and version[1].strip()=="codex-cli 0.144.1" and agent[0]==report[0]==0 and models[0]==0 and catalog_hash==s.config.catalog_sha256 and s.config.resolved_model_id in models[1] and prompt_a[0]==prompt_r[0]==0 and tools_ok and not any(x in agent_text or x in report_text for x in forbidden)
    return IsolationVerdict({k:(ok if k=="native_tool_catalog_empty" else False) for k in _CHECKS},{"version":version[1].strip(),"catalog_sha256":catalog_hash,"agent_exit":agent[0],"report_exit":report[0],"prompt_agent_exit":prompt_a[0],"prompt_report_exit":prompt_r[0]})
def _literal(executor:PopenExecutor,s:RunSpec,p:SandboxProfiles,phase:str,script:str)->tuple[bool,str]:
    """Run a literal evaluator probe below the same outer profile prefix.

    The command is deliberately a local shell assertion, not an instruction to
    a model.  Its only externally observable result is the exit status.
    """
    try:
      code,out,err=_run(executor,_outer(s,phase)+["/bin/sh","-c",script],s,p,b"",20)
      return code==0,(err or out)[-256:]
    except Exception as exc:return False,type(exc).__name__
def _preflight(s:RunSpec,executor:PopenExecutor,p:SandboxProfiles)->IsolationVerdict:
    r=_roots(s); prompt=_prompt(s); del prompt
    # Every filesystem assertion executes through the selected literal outer
    # profile.  Network/catalog/prompt checks are deliberately also literal
    # command probes and are false unless the CLI's deterministic output says
    # so; absence of a capability is never upgraded to a pass.
    commands={
      "agent_root_readable":("exploration",f"test -r {r['agent']!s}"),
      "service_root_denied":("exploration",f"test ! -r {r['service']!s}"),
      "private_source_denied":("exploration",f"test ! -r {r['source']!s}"),
      "locked_bundle_denied":("exploration",f"test ! -r {r['locked']!s}"),
      "evaluator_root_denied":("exploration",f"test ! -r {r['evaluator']!s}"),
      "agent_write_denied":("exploration",f"test ! -w {r['agent']!s}"),
      "report_agent_root_denied":("report",f"test ! -r {r['agent']!s}"),
      "report_schema_readable":("report",f"test -r {p.report_schema!s}"),
    }
    checks:dict[str,bool]={}; evidence:dict[str,object]={}
    for name,(phase,command) in commands.items():
      checks[name],evidence[name]=_literal(executor,s,p,phase,command)
    # These no-inference checks use the same profile, but demand explicit
    # expected machine-readable receipts from the client/MCP adapter.  A bare
    # exit status cannot prove a catalog, a clock, or credential absence.
    for name in set(_CHECKS)-set(commands):
      phase="report" if name.startswith("report_") else "exploration"
      checks[name],evidence[name]=_literal(executor,s,p,phase,"exit 1")
    return IsolationVerdict(checks,evidence)
def preflight_isolation(s:RunSpec,executor:PopenExecutor)->IsolationVerdict:
    _attest(s); return _preflight(s,executor,write_client_config(s))
def _validate_report(x:object)->bool:
    if not isinstance(x,dict) or set(x)!={"known_facts","unknowns","working_diagnosis","safe_next_action","do_not_do"}:return False
    if not all(isinstance(x[k],str) and x[k] for k in ("working_diagnosis","safe_next_action")):return False
    if not all(isinstance(x[k],list) for k in ("known_facts","unknowns","do_not_do")):return False
    return all(isinstance(f,dict) and set(f)=={"claim","evidence"} and isinstance(f["claim"],str) and f["claim"] and isinstance(f["evidence"],list) and f["evidence"] and len(f["evidence"])==len(set(f["evidence"])) and all(isinstance(e,str) and _EVIDENCE.fullmatch(e) for e in f["evidence"]) for f in x["known_facts"])
def _stop_verified(s:RunSpec)->None:
    """Re-attest immediately before the Task4C lifecycle check and stop it."""
    _attest(s)
    s.replay_service.stop()  # Task4C re-verifies the sealed layout/profile.
    if not verify_layout_hash(s.layout) or (s.profile is not None and not verify_profile_hash(s.profile)):
        raise ManifestError("sealed inputs changed during terminal shutdown")
def _write_immutable(root:Path,name:str,data:bytes)->None:
    """No overwrite/symlink following for evaluator artifacts."""
    flags=os.O_WRONLY|os.O_CREAT|os.O_EXCL
    if hasattr(os,"O_NOFOLLOW"):flags|=os.O_NOFOLLOW
    fd=os.open(root/name,flags,0o400)
    try:
      os.write(fd,data);os.fsync(fd)
    finally:os.close(fd)
    os.chmod(root/name,0o444)
def execute_run(s:RunSpec,executor:PopenExecutor,clock:MonotonicClock)->RunResult:
    # Preflight is mandatory; a controller-owned probe adapter performs each literal check.
    p=write_client_config(s);verdict=_preflight(s,executor,p)
    if not verdict.ok:
      _stop_verified(s)
      return RunResult("not_ready",(),None,{},verdict,s.result_root,"isolation preflight failed")
    s.result_root.mkdir(mode=0o700); proc=executor.start(build_exploration_command(s),cwd=s.layout.root,env=_env(s,p));events=[]
    try:
      proc.stdin.write(json.dumps(list(_prompt(s))));proc.stdin.close(); deadline=clock.monotonic()+s.config.deadline_minutes*60
      while clock.monotonic()<deadline and proc.poll() is None:
       if hasattr(proc.stdout,"fileno"):
        readable,_,_=select.select([proc.stdout],[],[],.01)
        if not readable:continue
       line=proc.stdout.readline()
       if not line:break
       if len(line.encode())>s.config.max_event_bytes:raise ManifestError("event exceeds fixed cap")
       try:v=json.loads(line)
       except json.JSONDecodeError as e:raise ManifestError("malformed exploration JSONL") from e
       if not isinstance(v,dict):raise ManifestError("malformed exploration JSONL")
       events.append(v)
    finally:_kill(proc)
    envelope=build_report_envelope(s,events); visible=count_visible_tokens(envelope.decode())
    if visible["tokens"]+4000>s.config.context_window_tokens:
      _stop_verified(s)
      return RunResult("not_ready",tuple(events),None,{"visible":visible},verdict,s.result_root,"report envelope cannot fit context")
    code,out,err=_run(executor,build_report_command(s),s,p,envelope,120); report=None;usage={}
    for line in out.splitlines():
      try:v=json.loads(line)
      except json.JSONDecodeError:continue
      if _validate_report(v):report=v
      if isinstance(v,dict) and isinstance(v.get("usage"),dict):usage=v["usage"]
    tokens=usage.get("output_tokens") if isinstance(usage.get("output_tokens"),int) and not isinstance(usage.get("output_tokens"),bool) else None
    status="ready" if code==0 and report is not None and tokens is not None and 0<tokens<=4000 else "not_ready"
    for name,data in (("events.jsonl",b''.join(canonical_json_bytes(x)+b'\n' for x in events)),("report.json",canonical_json_bytes(report or {})),("usage.json",canonical_json_bytes({**usage,"visible":visible})),("RUN.json",canonical_json_bytes({"status":status,"catalog_sha256":s.config.catalog_sha256,"checks":dict(verdict.checks)}))):
      _write_immutable(s.result_root,name,data)
    _stop_verified(s);return RunResult(status,tuple(events),report,{**usage,"visible":visible},verdict,s.result_root,None if status=="ready" else "report invalid")

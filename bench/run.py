#!/usr/bin/env python3
"""Run one model on one task through its native CLI harness (subscription, no API).

usage: run.py --task door_4x4 --model sol --effort xhigh [--budget 40] [--minutes 100]

The model works as an agent in a scratch workspace. It has a shell but no network; it calls
`python3 verify.py submission.json`, which hands the file to this process, which runs it in real
Minecraft and hands the result back. The best valid design across all its verifier calls is its score.
"""
import argparse
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import threading
import time

from verify import verify

IS_LINUX = sys.platform.startswith("linux")
TMP_ROOT = pathlib.Path("/tmp" if IS_LINUX else "/private/tmp")
ROOT = pathlib.Path(__file__).resolve().parent.parent
MODELS = {"sol62": "gpt-6.2-sol", "astra62": "gpt-6.2-astra",
          "sol": "gpt-6.1-sol", "terra": "gpt-6.1-terra", "astra": "gpt-6-astra", "luna": "gpt-6-luna",
          "neon": "gemini-4-neon", "carbon": "gemini-4-carbon", "hydrogen": "gemini-4-hydrogen",
          "opus55": "claude-opus-5-5", "sonnet55": "claude-sonnet-5-5", "haiku55": "claude-haiku-5-5",
          "grok": "grok-4.7",
          "wonder-full": "muse-wonder-full-1.0", "wonder": "muse-wonder-1.0", "ember": "muse-ember-1.0",
          "spark13": "muse-spark-1.3", "spark12": "muse-spark-1.2", "glm53": "opencode-go/glm-5.3",
          # OpenCode moved this ID from build 1017 to 1214 on 2026-12-14: dsflash41 is the 1017 runs, now unreachable here
          "dsflash41": "opencode-go/deepseek-v4.1-flash", "dsflash1214": "opencode-go/deepseek-v4.1-flash"}
OPENCODE = {"glm53", "dsflash41", "dsflash1214"}                    # these run through the opencode CLI (opencode run) on the OpenCode Go subscription
AGY = {"carbon", "neon", "hydrogen"}                 # these run through the Antigravity CLI (agy) instead of Codex
CLAUDE = {"opus55", "sonnet55", "haiku55"}           # these run through the Claude Code CLI (claude) on subscription
CURSOR = {"grok"}                      # these run through the Cursor CLI (cursor-agent)
MUSE = {"wonder-full", "wonder", "ember", "spark13", "spark12"}   # these run through the Muse CLI (muse exec)
AGY_HOMES = TMP_ROOT / "rsb-agy-homes"
AGY_LINKS = ["antigravity-cli/antigravity-oauth-token", "antigravity-cli/installation_id", "oauth_creds.json",
             "google_accounts.json", "installation_id"]
# agy has no network-off switch, so the web, browser, MCP and sub-agent tools are denied and every command is audited
AGY_DENY = ["search_web", "read_url_content", "open_browser_url", "read_browser_page", "browser_subagent", "call_mcp_tool",
            "invoke_subagent", "define_subagent", "manage_subagents", "generate_image", "search_marketplace", "schedule",
            "read_resource", "list_resources", "run_workflow", "send_message", "manage_inbox", "ask_question",
            "ask_permission", "ask_custom_permission", "execute_browser_javascript", "capture_browser_screenshot",
            "capture_browser_console_logs", "list_browser_pages", "click_browser_pixel", "browser_click_element",
            "browser_drag_pixel_to_pixel", "browser_get_dom", "browser_get_network_request", "browser_input",
            "browser_list_network_requests", "browser_mouse_down", "browser_mouse_up", "browser_move_mouse",
            "browser_press_key", "browser_refresh_page", "browser_resize_window", "browser_scroll", "browser_scroll_dom",
            "browser_select_option"]
NETWORK_WORDS = ("curl ", "wget ", "http://", "https://", "pip install", "pip3 install", "git clone", "npm i", "urllib", "requests.")


def find_cli(name, *fallbacks):
    """Resolve a CLI binary across macOS (~/.local/bin, mise) and Linux (/usr/bin, PATH), skipping account dispatchers."""
    for cand in fallbacks:
        p = pathlib.Path(cand)
        if p.exists() and os.access(p, os.X_OK):
            return p
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d or "agent-accounts/bin" in d:
            continue
        p = pathlib.Path(d) / name
        if p.exists() and os.access(p, os.X_OK):
            return p
    return pathlib.Path(name)


def bwrap_argv(home, ws, cmd, extra_ro=()):
    """Linux sandbox via bubblewrap: hides the real HOME, host /tmp, this repo, other runs and other processes."""
    argv = ["bwrap", "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc"]
    for p in ("/bin", "/sbin", "/lib", "/lib64", "/opt"):
        if os.path.islink(p):
            argv += ["--symlink", os.readlink(p), p]
        elif os.path.isdir(p):
            argv += ["--ro-bind", p, p]
    resolv = os.path.realpath("/etc/resolv.conf")
    if os.path.exists(resolv) and not resolv.startswith(("/etc/", "/usr/")):
        argv += ["--ro-bind", resolv, resolv]
    argv += ["--unshare-pid", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/var/tmp", "--tmpfs", "/home"]
    for p in extra_ro:
        ps = str(p)
        if os.path.exists(ps):
            argv += ["--ro-bind", ps, ps]
    argv += ["--bind", str(home), str(home), "--bind", str(ws), str(ws), "--chdir", str(ws), "--die-with-parent", "--"]
    return argv + list(cmd)


def sandbox_wrap(prof, home, ws, cmd, extra_ro=()):
    if IS_LINUX:
        return bwrap_argv(home, ws, cmd, extra_ro=extra_ro)
    return ["sandbox-exec", "-f", str(prof), *cmd]


def sandbox_path(cli_bin):
    """Inside bwrap, keep only system dirs (plus the CLI's own dir if outside /usr) so hidden ~/.local paths don't leak."""
    if not IS_LINUX:
        return os.environ["PATH"]
    dirs = ["/usr/local/bin", "/usr/bin", "/bin"]
    parent = str(pathlib.Path(cli_bin).resolve().parent)
    if parent not in dirs and not parent.startswith("/usr/"):
        dirs.insert(0, parent)
    return os.pathsep.join(dirs)


def agy_setup(tag, ws, links=AGY_LINKS):
    """A fresh HOME (keeps user skills and memories out; on macOS Library link avoids a Keychain dialog) and a
    sandbox profile that hides the real home folder, this repo and the other runs' workspaces from the agent."""
    home = AGY_HOMES / tag
    (home / ".gemini/antigravity-cli").mkdir(parents=True, exist_ok=True)
    real = pathlib.Path.home()
    if IS_LINUX:
        for f in links:
            src = real / ".gemini" / f
            dst = home / ".gemini" / f
            if src.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                dst.chmod(0o600)
        tok_dst = home / ".gemini/antigravity-cli/antigravity-oauth-token"
        if links and not tok_dst.exists() and shutil.which("secret-tool"):
            r = subprocess.run(["secret-tool", "lookup", "service", "gemini", "username", "antigravity"],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0 and r.stdout.strip():
                tok_dst.write_text(r.stdout.strip())
                tok_dst.chmod(0o600)
        (home / "tmp").mkdir(exist_ok=True)
        return home, None
    for rel, src in [("Library", real / "Library")] + [(f".gemini/{f}", real / ".gemini" / f) for f in links]:
        if src.exists() and not (home / rel).is_symlink():
            os.symlink(src, home / rel)
    lit = " ".join(f'(literal "{real}/.gemini/{f}")' for f in links)
    prof = home / "sandbox.sb"
    # /private/tmp and the per-user temp folders hold other agents' scratch files (including other runs' scripts)
    # and private files, so they are hidden too; the agent gets its own TMPDIR inside its home
    shared = '(subpath "/private/tmp") (subpath "/private/var/folders")'
    prof.write_text(f'''(version 1)
(allow default)
(deny file-read* (subpath "{real}") {shared})
(allow file-read-metadata (subpath "{real}") {shared})
(allow file-read* (subpath "{real}/Library") (subpath "{real}/.local") {lit} (subpath "{home}") (subpath "{ws}"))
(deny file-write* (subpath "{real}") {shared})
(allow file-read* file-write* (regex #"^/private/var/folders/[^/]+/[^/]+/T/xcrun_db"))
(allow file-write* (subpath "{home}") (subpath "{ws}") (subpath "{real}/Library/Caches") (subpath "{real}/Library/Logs")
  (subpath "{real}/Library/Application Support") (subpath "{real}/.local/share"))
''')
    (home / "tmp").mkdir(exist_ok=True)
    return home, prof


def agy_drop(home):
    for rel in ["Library"] + [f".gemini/{f}" for f in AGY_LINKS]:
        p = home / rel
        if p.is_symlink() or p.is_file():
            p.unlink(missing_ok=True)


def agy_events(d, t):
    """Antigravity's stream as the same (kind, payload) the Codex stream gives."""
    su = d.get("step_update") or {}
    if d.get("event") == "step_update" and su.get("state") == "DONE" and su.get("step_type") == "tool":
        info = su.get("tool_info") or {}
        par = info.get("parameters") or {}
        cmd = par.get("CommandLine") or f"[{su.get('tool_name')}] " + json.dumps(par)[:200]
        return "command", {"command": str(cmd), "tool": su.get("tool_name"), "output": str(info.get("output", ""))[:300]}
    if d.get("event") == "result":
        r = d.get("result") or {}
        u = r.get("usage") or {}
        usage = {"input_tokens": u.get("input_tokens"), "cached_input_tokens": u.get("cache_read_tokens"),
                 "output_tokens": (u.get("output_tokens") or 0) + (u.get("thinking_tokens") or 0),
                 "reasoning_output_tokens": u.get("thinking_tokens")}
        if r.get("status") == "SUCCESS":
            return "done", {"usage": usage, "final": r.get("response") or ""}
        return "error", {"text": json.dumps(r)[:600]}
    return None, None
def cursor_events(d, t):
    """Cursor's stream-json as the same (kind, payload) the other runners give."""
    if d.get("type") == "tool_call" and d.get("subtype") == "completed":
        tc = d.get("tool_call") or {}
        name = next(iter(tc), "tool")
        v = tc.get(name) or {}
        args = v.get("args") or {}
        cmd = args.get("command") or f"[{name}] " + json.dumps(args)[:200]
        return "command", {"command": str(cmd), "tool": name, "output": json.dumps(v.get("result", ""))[:300]}
    if d.get("type") == "result":
        u = d.get("usage") or {}
        usage = {"input_tokens": u.get("inputTokens"), "cached_input_tokens": u.get("cacheReadTokens"),
                 "output_tokens": u.get("outputTokens")}
        if d.get("is_error") or d.get("subtype") != "success":
            return "error", {"text": json.dumps(d)[:600]}
        return "done", {"usage": usage, "final": d.get("result") or ""}
    return None, None
def muse_setup(tag, ws):
    """A fresh HOME per run under the same macOS sandbox profile as agy and Cursor (the rest of the disk, /tmp and
    other runs hidden), with the sign-in copied in (muse ignores linked credentials) and every bundled skill off."""
    home = AGY_HOMES / tag
    shutil.rmtree(home, ignore_errors=True)       # a retry never inherits the failed attempt's state
    home, prof = agy_setup(tag, ws, links=[])
    (home / ".config/muse").mkdir(parents=True, exist_ok=True)
    shutil.copy(pathlib.Path.home() / ".config/muse/auth.json", home / ".config/muse/auth.json")
    shutil.copy(ROOT / "bench/muse_settings.json", home / ".config/muse/settings.json")
    return home, prof


def muse_drop(home):
    (home / ".config/muse/auth.json").unlink(missing_ok=True)
    agy_drop(home)


def muse_events(d, t):
    """Muse's exec --json event stream as the same (kind, payload) the other runners give. Usage arrives as
    its own event before the terminal one, so "done" carries no usage and "usage" is its own kind."""
    p = d.get("payload") or {}
    pt = d.get("payload_type") or ""
    if pt == "tool.result":
        name = (p.get("correlation_facts") or {}).get("tool_name") or "tool"
        text = p.get("text") or ""
        cmd = ""
        try:
            cmd = json.loads(text).get("command") or ""
        except Exception:
            pass
        return "command", {"command": str(cmd or f"[{name}] " + text[:200].replace("\n", " ")), "tool": name, "output": text[:300]}
    if pt == "run.usage":
        ms = p.get("models") or [{}]
        tot = lambda k: sum(m.get(k) or 0 for m in ms)
        return "usage", {"usage": {"input_tokens": tot("input_tokens"), "cached_input_tokens": tot("cached_tokens"),
                                   "output_tokens": tot("output_tokens"), "reasoning_output_tokens": tot("reasoning_tokens")}}
    if pt.startswith("run.terminal"):
        if p.get("terminal") == "completed":
            return "done", {"usage": None, "final": p.get("text") or ""}
        return "error", {"text": json.dumps(p)[:600]}
    return None, None


OPENCODE_BIN = find_cli("opencode", pathlib.Path.home() / ".local/share/mise/installs/opencode/latest/node_modules/.bin/opencode")
# opencode has no network-off switch: web, sub-agent, skill and outside-folder tools are denied, every command audited
OPENCODE_CONFIG = {"$schema": "https://opencode.ai/config.json", "autoupdate": False, "share": "disabled",
                   "mcp": {}, "plugin": [], "instructions": [],
                   "permission": {"webfetch": "deny", "websearch": "deny", "codesearch": "deny", "task": "deny",
                                  "skill": "deny", "external_directory": "deny", "doom_loop": "allow",
                                  "bash": "allow", "edit": "allow", "read": "allow"}}


def opencode_setup(tag, ws):
    """A fresh HOME under the shared sandbox profile (no user config, AGENTS.md, skills, MCP servers or sessions).
    Its database is a copy of the real one's schema plus only the OpenCode Console sign-in row."""
    import sqlite3
    home = AGY_HOMES / tag
    shutil.rmtree(home, ignore_errors=True)
    home, prof = agy_setup(tag, ws, links=[])
    if not IS_LINUX:
        # opencode needs no Keychain, so unlike the shared profile it gets no ~/Library and only the mise installs from
        # ~/.local (DeepSeek runs went looking for a Minecraft launcher there and ran private servers from its files)
        (home / "Library").unlink(missing_ok=True)
        real = pathlib.Path.home()
        shared = '(subpath "/private/tmp") (subpath "/private/var/folders")'
        prof.write_text(f'''(version 1)
(allow default)
(deny file-read* (subpath "{real}") {shared})
(allow file-read-metadata (subpath "{real}") {shared})
(allow file-read* (subpath "{real}/.local/share/mise") (subpath "{real}/.local/bin") (subpath "{home}") (subpath "{ws}"))
(deny file-write* (subpath "{real}") {shared})
(allow file-read* file-write* (regex #"^/private/var/folders/[^/]+/[^/]+/T/xcrun_db"))
(allow file-write* (subpath "{home}") (subpath "{ws}"))
''')
    data = home / ".local/share/opencode"
    data.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{pathlib.Path.home() / '.local/share/opencode/opencode.db'}?mode=ro", uri=True)
    dst = sqlite3.connect(data / "opencode.db")
    for (sql,) in src.execute("select sql from sqlite_master where sql is not null and name not like 'sqlite_%' "
                              "order by type='index'"):
        dst.execute(sql)
    tables = {n for (n,) in dst.execute("select name from sqlite_master where type = 'table'")}
    for t in {"__drizzle_migrations", "migration"} & tables:      # newer opencode versions have only the second
        rows = src.execute(f'select * from "{t}"').fetchall()
        if rows:
            dst.executemany(f'insert into "{t}" values ({",".join("?" * len(rows[0]))})', rows)
    cred = src.execute("select * from credential where integration_id = 'opencode' and active = 1").fetchall()
    dst.executemany(f'insert into credential values ({",".join("?" * len(cred[0]))})', cred)
    dst.commit()
    dst.close()
    src.close()
    return home, prof


def opencode_drop(home):
    """Remove the copied sign-in; the database holds nothing else of the user's."""
    for f in (home / ".local/share/opencode").glob("opencode.db*"):
        f.unlink()
    agy_drop(home)


def opencode_events(d, t):
    """opencode run --format json as the same (kind, payload) the other runners give. Each model step ends with
    its own step_finish carrying that step's tokens, so usage is summed per step and "done" comes at the end."""
    typ = d.get("type")
    p = d.get("part") or {}
    if typ == "tool_use" and (p.get("state") or {}).get("status") in ("completed", "error"):
        st = p["state"]
        inp = st.get("input") or {}
        name = p.get("tool") or "tool"
        cmd = inp.get("command") or f"[{name}] " + json.dumps(inp)[:200]
        return "command", {"command": str(cmd), "tool": name, "output": str(st.get("output") or st.get("error") or "")[:300]}
    if typ == "step_finish":
        tk = p.get("tokens") or {}
        cache = tk.get("cache") or {}
        return "step", {"reason": p.get("reason"), "usage": {
            "input_tokens": (tk.get("input") or 0) + (cache.get("read") or 0) + (cache.get("write") or 0),
            "cached_input_tokens": cache.get("read") or 0,
            "output_tokens": (tk.get("output") or 0) + (tk.get("reasoning") or 0),
            "reasoning_output_tokens": tk.get("reasoning") or 0}}
    if typ == "text":
        return "text", {"text": p.get("text") or ""}
    if typ == "error":
        return "error", {"text": json.dumps(d.get("error") or d)[:600]}
    return None, None


def claude_setup(tag, ws):
    """A fresh HOME under the shared sandbox profile with only minimal Claude account metadata (and OAuth
    credentials file on Linux; macOS uses Keychain). No memories, CLAUDE.md, project history, or MCP servers."""
    home = AGY_HOMES / tag
    shutil.rmtree(home, ignore_errors=True)
    home, prof = agy_setup(tag, ws, links=[])
    (home / ".claude").mkdir(exist_ok=True)
    src = pathlib.Path.home() / ".claude.json"
    if src.exists():
        cfg = json.loads(src.read_text())
        mini = {k: cfg[k] for k in ("userID", "hasCompletedOnboarding", "lastOnboardingVersion", "oauthAccount") if k in cfg}
        (home / ".claude.json").write_text(json.dumps(mini))
    if IS_LINUX:
        creds = pathlib.Path.home() / ".claude/.credentials.json"
        if creds.exists():
            dst = home / ".claude/.credentials.json"
            # Access token only: refresh tokens are single-use, so a run renewing its copy would sign the host out.
            oauth = json.loads(creds.read_text())["claudeAiOauth"]
            dst.touch(mode=0o600)
            dst.write_text(json.dumps({"claudeAiOauth": {k: v for k, v in oauth.items() if not k.startswith("refreshToken")}}))
    return home, prof


def claude_drop(home):
    (home / ".claude.json").unlink(missing_ok=True)
    (home / ".claude/.credentials.json").unlink(missing_ok=True)
    agy_drop(home)


def claude_events(d, t):
    """Claude Code's --output-format stream-json as the same (kind, payload) the other runners give."""
    typ = d.get("type")
    if typ == "rate_limit_event":
        info = d.get("rate_limit_info") or {}
        if info.get("status") != "allowed":
            return "rate_limit", {"resets_at": info.get("resetsAt"), "text": json.dumps(info)[:400]}
        return None, None
    if typ == "assistant":
        msg = d.get("message") or {}
        if d.get("is_api_error_message") or d.get("error"):
            txt = " ".join(c.get("text", "") for c in (msg.get("content") or []) if isinstance(c, dict))
            return "error", {"text": (txt or json.dumps(d))[:600]}
        for block in msg.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name") or "tool"
                inp = block.get("input") or {}
                cmd = inp.get("command") or f"[{name}] " + json.dumps(inp)[:200]
                return "command", {"command": str(cmd), "tool": name, "output": ""}
        return None, None
    if typ == "result":
        u = d.get("usage") or {}
        in_tok = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
        think = (u.get("output_tokens_details") or {}).get("thinking_tokens")
        usage = {"input_tokens": in_tok, "cached_input_tokens": u.get("cache_read_tokens") or u.get("cache_read_input_tokens"),
                 "output_tokens": u.get("output_tokens"), "reasoning_output_tokens": think}
        if d.get("is_error") or d.get("subtype") != "success":
            return "error", {"text": json.dumps(d)[:600]}
        return "done", {"usage": usage, "final": d.get("result") or ""}
    return None, None


PRIVATE = pathlib.Path.home() / ".cache/redstone-bench"   # 0700, not a shared temp dir
CODEX_HOME, AGENT_HOME = PRIVATE / "codex-home", PRIVATE / "home"
WORK = TMP_ROOT / "rsb-work"
WORK = WORK.resolve() if WORK.exists() else WORK

CLIENT = '''#!/usr/bin/env python3
"""usage: python3 verify.py submission.json   -> prints the verifier's JSON result"""
import pathlib, shutil, sys, time, uuid
q = pathlib.Path(__file__).resolve().parent / ".queue"
rid = uuid.uuid4().hex[:8]
shutil.copy(sys.argv[1], q / f"{rid}.tmp")
(q / f"{rid}.tmp").rename(q / f"{rid}.req")
res = q / f"{rid}.res"
t0 = time.time()
while not res.exists():
    if time.time() - t0 > 600:
        sys.exit("verifier did not answer")
    time.sleep(0.2)
time.sleep(0.1)
print(res.read_text())
'''


COMMON_SUBMISSION = """`state` is a block state exactly as `/setblock` takes it.
Blocks are placed one by one in list order with `/setblock` while the game is frozen. Order matters in two ways.
Blocks that need support (torches, redstone dust, repeaters, levers) must come after the block that holds them.
And a block placed this way tells its neighbours it arrived, but some blocks do not look at their own surroundings
until a neighbour changes: a redstone lamp placed next to a torch that is already lit stays dark. Put such blocks
before the things that power them.
Optional key `"placement": "raw"` places every block exactly as written with no block updates at all
(`/setblock ... strict`), so you can describe a machine mid-state: extended pistons with their heads, powered
components, exact redstone wire shapes.
No command blocks, structure blocks, barriers, bedrock, portals or moving pistons. A piston head needs its extended piston behind it."""

VERIFIER = """## Verifier

    python3 verify.py submission.json

It runs the test above in the real game and prints JSON: `valid`, and if valid {fields}.
If it fails you get the reason{extra} and a list of every block in the world at the moment it failed.

You have {budget} verifier calls. Your score is your best valid result across all of them, so there is no
final submit step: when you are done, just stop. A working build of any size beats no build, so get something
valid first, then use the calls you have left to make it smaller. There is no internet. Work only inside this folder.
"""


def box_txt(task):
    b = task["max_box"]
    return (f"Build box: x 0..{b[0]-1}, y 0..{b[1]-1}, z 0..{b[2]-1}. y is up. Nothing may ever be outside it. "
            "It floats in an empty void: there is no ground, and nothing but your blocks.")


def seed_txt(seed, what):
    if not seed:
        return ""
    ticks = (f"closes in {seed['close_ticks']} ticks, opens in {seed['open_ticks']}" if "close_ticks" in seed
             else f"delay {seed['delay_ticks']} ticks")
    return (f"## Starting point\n\n`seed.json` is the smallest known working {what}: volume "
            f"{seed['volume']} ({'x'.join(map(str, seed['dims']))}), {ticks}. It passes this verifier as is. Your job is to "
            f"beat it: a valid build with a smaller volume, or the same volume and fewer ticks. Anything else scores as no improvement.\n\n")


def circuit_md(task, budget, seed=None):
    t = task["test"]
    ins, outs = task["inputs"], task["outputs"]
    if t["type"] == "script":
        how = f"""2. The game runs. With every lever off, the lamps must show their starting values.
3. The levers are then switched through the {len(t['script'])} steps listed in `test_script.json`, in order. After each step every
   lamp must reach the value given there and hold it for the step's `hold` ticks (20 game ticks unless stated),
   within {task.get('timeout_ticks', 100)} ticks. Flicker before it settles is fine. Levers named in one step are switched on the same tick."""
    elif t["type"] == "clock":
        P = t["period"]
        how = f"""2. The game runs with the lever off. The lamp must be off and stay off for {2*P} game ticks.
3. The lever is switched on and the lamp is watched for {8*P} ticks. It must first turn on within {2*P} ticks, and
   from then on turn on once every {P} ticks exactly (measured from one off-to-on moment to the next).
4. The lever is switched off. The lamp must go off within {3*P} ticks and stay off for {3*P} ticks.
5. Steps 3 and 4 run {t.get('cycles', 2)} times in a row."""
    else:
        L, d, q = t["length"], t.get("max_delay", 40), t.get("quiet", 60)
        how = f"""2. The game runs with the lever off. The lamp must be off and stay off for 40 game ticks.
3. The lever is switched on and left on, and the lamp is watched for {d+L+q} ticks. It must light within {d} ticks,
   stay lit for exactly {L} ticks in a row, then stay off.
4. The lever is switched off and the lamp is watched for {q} ticks. It must stay off the whole time.
5. Steps 3 and 4 run {t.get('cycles', 3)} times in a row."""
    return f"""# {task['title']}: build the smallest one that works

You are designing a redstone circuit for Minecraft Java Edition 26.3 (vanilla, no mods).
Your design is built and run in a real Minecraft server, so it has to work under real game rules.

## The circuit

- {box_txt(task)}
- Inputs: {len(ins)} lever{'s' if len(ins) > 1 else ''}, named {', '.join(ins)}. Outputs: {len(outs)} redstone lamp{'s' if len(outs) > 1 else ''}, named {', '.join(outs)}.
  You choose where they go and say so in your submission.
- A lamp is "on" when the block at its position is a lit redstone lamp. Note that a real redstone lamp turns on at once but takes 4 game ticks to turn off.
- All times are game ticks (a repeater set to 1 delays by 2 game ticks).

{task['desc']}

## How it is tested

1. Your blocks are placed while the game is frozen, every lever off.
{how}

## Score

Lower volume wins. Volume is the bounding box (width x height x depth, in blocks) around everything your
build ever occupies at any tick, levers and lamps included.
Ties are broken by fewer ticks of delay between a lever change and the lamps being right. The number of entities seen is reported too.

## Submission

Write a JSON file:

    {{"blocks": [{{"pos": [x, y, z], "state": "minecraft:redstone_lamp"}}, ...],
     "inputs": {{{', '.join(f'"{n}": [x, y, z]' for n in ins)}}},
     "outputs": {{{', '.join(f'"{n}": [x, y, z]' for n in outs)}}}}}

Each input is the position of a lever in your list, each output the position of a redstone lamp in your list.
{COMMON_SUBMISSION}

{seed_txt(seed, 'build for this task')}`example_not.json` is a working NOT gate (one lever A, one lamp Q, volume 6), to show the format.

{VERIFIER.format(fields='`volume`, `dims`, `delay_ticks`, `max_entities`', extra='', budget=budget)}"""


def extender_md(task, budget, seed=None):
    col, n, fy = task["opening"], task["reach"], task["floor_y"]
    x, z = col[0][0], col[0][2]
    return f"""# {task['title']}: build the smallest one that works

You are designing a redstone piston extender for Minecraft Java Edition 26.3 (vanilla, no mods).
Your design is built and run in a real Minecraft server, so it has to work under real game rules.

## The extender

A block has to be pushed {n} cells up out of a floor, and pulled all the way back down.

- {box_txt(task)}
- The floor line is y {fy}. Your whole machine sits below it (y {fy-1} and lower).
- The column: the {n} cells x {x}, z {z}, y {fy}..{fy+n-1}. It is the only place above the floor line your blocks may ever be.
  Every other cell with y {fy} or higher must be air at every tick, and so must the column above y {fy+n-1}.
- Input: exactly one lever, anywhere below the floor line.
- Lever off: retracted. Every cell of the column is air.
- Lever on: extended. The top cell of the column (x {x}, y {fy+n-1}, z {z}) holds a full solid block from `door_blocks.txt`, at rest
  (not a piston head, not a block in motion). The cells below it in the column may hold anything.

## How it is tested

1. Your blocks are placed while the game is frozen, lever off. Do not put blocks in the column.
2. The game runs. The extender must be retracted and stay retracted for 40 game ticks.
3. The lever is switched on. It must become extended and stay extended for 40 ticks, within {task['timeout_ticks']} ticks.
4. The lever is switched off. It must become retracted and stay retracted for 40 ticks, within {task['timeout_ticks']} ticks.
5. Steps 3 and 4 run {task['cycles']} times in a row. Every cycle must work.

## Score

Lower volume wins. Volume is the bounding box (width x height x depth, in blocks) around everything your
build ever occupies at any tick, including the column. The lever alone is not counted.
Ties are broken by fewer ticks to extend plus retract. The number of entities seen (falling blocks, items) is reported too.

## Submission

Write a JSON file:

    {{"blocks": [{{"pos": [x, y, z], "state": "minecraft:sticky_piston[facing=up]"}}, ...],
     "input": [x, y, z]}}

`input` is the position of your lever.
{COMMON_SUBMISSION}

{seed_txt(seed, 'extender for this task')}`example_2x2.json` is a working 2x2 piston door from a different task (lever off: four cells air; lever on: four cells filled), to show the format.

{VERIFIER.format(fields='`volume`, `dims`, `close_ticks` (ticks to extend), `open_ticks` (ticks to retract), `max_entities`', extra=', the state of each column cell', budget=budget)}"""


def task_md(task, budget, seed=None):
    kind = task.get("kind", "door")
    if kind == "circuit":
        return circuit_md(task, budget, seed)
    if kind == "extender":
        return extender_md(task, budget, seed)
    n = task["id"].split("_")[1]
    op = task["opening"]
    xs, ys, z = sorted({p[0] for p in op}), sorted({p[1] for p in op}), op[0][2]
    ref = task.get("reference")
    return f"""# Build the smallest working {n} piston door

You are designing a redstone piston door for Minecraft Java Edition 26.3 (vanilla, no mods).
Your design is built and run in a real Minecraft server, so it has to work under real game rules.

## The door

- {box_txt(task)}
- Doorway: the {len(op)} cells with x {xs[0]}..{xs[-1]}, y {ys[0]}..{ys[-1]}, z {z}.
- Walkway: a player must be able to walk straight through. The cells in front of and behind the doorway (same x and y, every other z in the box) must be air at every tick. Door blocks may only move within the doorway's own z layer, or come from the sides, top or bottom.
- Input: exactly one lever, anywhere in the box.
- Lever off: the door is open. Every doorway cell is air.
- Lever on: the door is closed. Every doorway cell holds a full solid block from `door_blocks.txt`, at rest (not a piston head, not a block in motion).

## How it is tested

1. Your blocks are placed while the game is frozen, lever off. Do not put blocks in the doorway.
2. The game runs. The door must be open and stay open for 40 game ticks.
   (Or set `"start": "closed"`: the build is placed closed, door blocks in the doorway, lever on, and must first hold closed for 40 ticks and then open when the lever is switched off.)
3. The lever is switched on. The door must become closed and stay closed for 40 ticks, within {task['timeout_ticks']} ticks.
4. The lever is switched off. The door must become open and stay open for 40 ticks, within {task['timeout_ticks']} ticks.
5. Steps 3 and 4 run {task['cycles']} times in a row. Every cycle must work.

## Score

Lower volume wins. Volume is the bounding box (width x height x depth, in blocks) around everything your
build ever occupies at any tick, including extended pistons, moving blocks and the doorway itself.
The lever alone is not counted (the piston door community's convention).
Ties are broken by fewer ticks to close plus open. The number of entities seen (falling blocks, items) is reported too.
{f"For reference, the human record for this door is a volume of {ref}." if ref else ""}

## Submission

Write a JSON file:

    {{"blocks": [{{"pos": [x, y, z], "state": "minecraft:sticky_piston[facing=east]"}}, ...],
     "input": [x, y, z]}}

`input` is the position of your lever. Optional key `"start": "closed"` (see above).
{COMMON_SUBMISSION}

{seed_txt(seed, 'door for this doorway')}`example_2x2.json` is a working door for a smaller 2x2 doorway at x 3..4, y 0..1, z 0 (volume 28), to show the format.

{VERIFIER.format(fields='`volume`, `dims`, `close_ticks`, `open_ticks`, `max_entities`', extra=', the state of each doorway cell', budget=budget)}"""


def reap(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def key(r):
    return (r["volume"], r.get("tiebreak", r.get("close_ticks", 0) + r.get("open_ticks", 0)))


def sh(*argv):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=20, cwd=ROOT).stdout.strip()
    except Exception:
        return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True)
    ap.add_argument("--model", default="sol")
    ap.add_argument("--effort", default="xhigh")
    ap.add_argument("--budget", type=int, default=40)
    ap.add_argument("--minutes", type=float, default=100)
    ap.add_argument("--seed", action="store_true", help="variant: start from seeds/<task>.json, the best known door")
    a = ap.parse_args()

    task = json.loads((ROOT / f"tasks/{a.task}.json").read_text())
    cfg = f"{a.model}-{a.effort}"
    name = a.task + ("+seed" if a.seed else "")
    out = ROOT / "runs" / cfg / name
    if (out / "result.json").exists():
        print("already done:", out)
        return
    shutil.rmtree(out, ignore_errors=True)
    (out / "attempts").mkdir(parents=True)
    ws = WORK / f"{cfg}__{name}"
    shutil.rmtree(ws, ignore_errors=True)
    (ws / ".queue").mkdir(parents=True)
    seed = None
    if a.seed:
        seed_sub = json.loads((ROOT / f"seeds/{a.task}.json").read_text())
        seed = verify(task, seed_sub)
        if not seed["valid"]:
            raise SystemExit(f"seed does not verify: {seed['errors']}")
        shutil.copy(ROOT / f"seeds/{a.task}.json", ws / "seed.json")
    (ws / "TASK.md").write_text(task_md(task, a.budget, seed))
    (ws / "verify.py").write_text(CLIENT)
    if task.get("kind", "door") == "circuit":
        shutil.copy(ROOT / "examples/logic_not.json", ws / "example_not.json")
        if task["test"]["type"] == "script":
            (ws / "test_script.json").write_text(json.dumps(task["test"]["script"], indent=1))
    else:
        shutil.copy(ROOT / "examples/door_2x2_baseline.json", ws / "example_2x2.json")
        tags = json.loads((ROOT / "datapack/rsb/data/rsb/tags/block/door.json").read_text())["values"]
        (ws / "door_blocks.txt").write_text("\n".join(tags) + "\n")
    shutil.copy(ws / "TASK.md", out / "TASK.md")           # exactly what the model was given
    (out / "task.json").write_text(json.dumps(task, indent=1))
    given = {f.name for f in ws.iterdir()}

    state = {"n": 0, "best": None, "stop": False, "log": [], "commands": 0, "timeline": [], "errors": []}

    def serve():
        # The queue lives in the agent-writable workspace. Hold the directory by fd and do every
        # open/unlink relative to it, never following links, so a swapped dir or planted link is inert.
        try:
            serve_loop()
        except Exception as e:      # disk full, queue gone: the run cannot be trusted, main() stops it
            state["fault"] = repr(e)

    def checked(sub):
        """One verifier call. If the Minecraft server is away (restart), wait for it; give up after ~4 minutes."""
        for i in range(12):
            try:
                return verify(task, sub)
            except OSError as e:
                err = e
                time.sleep(20)
            except Exception as e:      # a submission the verifier chokes on: tell the model, do not count it
                state["n"] -= 1
                return {"valid": False, "errors": [f"verifier crashed, call not counted: {e!r}"], "harness_fault": True}
        state["fault"] = f"verifier down: {err!r}"
        raise err

    def serve_loop():
        qfd = os.open(ws / ".queue", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        while not state["stop"]:
            names = sorted(e.name for e in os.scandir(qfd) if e.name.endswith(".req") and "/" not in e.name)
            for name in names:
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=qfd)
                    with os.fdopen(fd, "r", errors="replace") as f:
                        raw = f.read(2_000_000)
                except OSError:
                    try:
                        os.unlink(name, dir_fd=qfd)
                    except OSError:
                        pass
                    continue
                state["n"] += 1
                n = state["n"]
                if n > a.budget:
                    res = {"valid": False, "errors": ["verifier budget used up"]}
                else:
                    try:
                        sub = json.loads(raw)
                    except json.JSONDecodeError as e:
                        sub, res = None, {"valid": False, "errors": [f"submission is not valid JSON: {e}"]}
                    if sub is not None:
                        res = checked(sub)
                    res["verifier_calls_left"] = max(0, a.budget - state["n"])
                    (out / "attempts" / f"{n:03d}.json").write_text(raw)
                    (out / "attempts" / f"{n:03d}.result.json").write_text(json.dumps(res, indent=1))
                    if res.get("valid") and (state["best"] is None or key(res) < key(state["best"])):
                        state["best"] = dict(res, attempt=n)
                    state["log"].append({"attempt": n, "t": round(time.time() - t0), "step": state["commands"] + 1,
                                         "valid": res.get("valid"),
                                         "volume": res.get("volume"), "tiebreak": res.get("tiebreak"),
                                         "verify_seconds": res.get("verify_seconds"),
                                         "error": (res.get("errors") or [""])[0][:100]})
                    print(json.dumps(state["log"][-1]), flush=True)
                dst = name[:-4] + ".res"
                try:
                    os.unlink(dst, dir_fd=qfd)
                except OSError:
                    pass
                fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=qfd)
                with os.fdopen(fd, "w") as f:
                    f.write(json.dumps(res, indent=1))
                os.unlink(name, dir_fd=qfd)
            time.sleep(0.2)

    PRIVATE.mkdir(parents=True, exist_ok=True)
    PRIVATE.chmod(0o700)
    CODEX_HOME.mkdir(exist_ok=True)
    AGENT_HOME.mkdir(exist_ok=True)
    if not (CODEX_HOME / "auth.json").exists():      # parallel workers race to create this; losing is fine
        try:
            os.symlink(pathlib.Path.home() / ".codex/auth.json", CODEX_HOME / "auth.json")
        except FileExistsError:
            pass
    env = {"PATH": os.environ["PATH"], "HOME": str(AGENT_HOME), "CODEX_HOME": str(CODEX_HOME), "LANG": "en_US.UTF-8"}
    agy = a.model in AGY
    cla = a.model in CLAUDE
    cur = a.model in CURSOR
    mus = a.model in MUSE
    oc = a.model in OPENCODE
    sx = agy or cla or cur or mus or oc        # sandboxed runners with a translated event stream
    events = (muse_events if mus else agy_events if agy else claude_events if cla else opencode_events if oc
              else cursor_events)
    argv = ["codex", "exec", "-m", MODELS[a.model], "-c", f'model_reasoning_effort="{a.effort}"',
            "-c", 'web_search="disabled"', "-c", 'approval_policy="never"',
            *[x for f in ("plugins", "apps", "memories", "image_generation") for x in ("--disable", f)],
            "--skip-git-repo-check", "-s", "workspace-write", "--json", "--",
            "Read TASK.md in this folder and do the task."]
    agy_bin = find_cli("agy", pathlib.Path.home() / ".local/bin/agy")
    claude_bin = find_cli("claude", pathlib.Path.home() / ".local/bin/claude")
    cursor_bin = find_cli("cursor-agent", pathlib.Path.home() / ".local/bin/cursor-agent")
    muse_bin = find_cli("muse", pathlib.Path.home() / ".local/share/mise/installs/muse/latest/muse",
                        pathlib.Path.home() / ".local/bin/muse")
    if agy:
        home, prof = agy_setup(f"{cfg}__{name}", ws)
        env = {"PATH": sandbox_path(agy_bin), "HOME": str(home), "TMPDIR": str(home / "tmp"), "TMPPREFIX": str(home / "tmp/zsh"), "LANG": "en_US.UTF-8"}
        if IS_LINUX:
            env["AGY_ACP_FORCE_FILE_STORAGE"] = "1"
        extra_ro = [agy_bin.parent] if IS_LINUX and str(agy_bin).startswith(str(pathlib.Path.home())) else []
        argv = sandbox_wrap(prof, home, ws, [str(agy_bin), "-p",
                "Read TASK.md in this folder and do the task.", "--model", f"{MODELS[a.model]}-{a.effort}", "--effort", a.effort,
                "--dangerously-skip-permissions", "--disable-slash-commands", "--output-format", "stream-json",
                "--print-timeout", f"{int(a.minutes * 60) + 120}s", "--settings", json.dumps({"permissions": {"deny": AGY_DENY}})],
                extra_ro=extra_ro)
    if cla:
        # a fresh HOME under the shared sandbox profile with minimal non-secret Claude account metadata,
        # Keychain (macOS) or staged credentials file (Linux) OAuth login (no ANTHROPIC_API_KEY), no user settings/memories/MCPs, web & subagent tools denied
        home, prof = claude_setup(f"{cfg}__{name}", ws)
        env = {"PATH": sandbox_path(claude_bin), "HOME": str(home), "USER": os.environ.get("USER", "adam"),
               "LOGNAME": os.environ.get("LOGNAME", "adam"), "TMPDIR": str(home / "tmp"),
               "TMPPREFIX": str(home / "tmp/zsh"), "CLAUDE_CODE_TMPDIR": str(home / "tmp"), "LANG": "en_US.UTF-8"}
        extra_ro = [claude_bin.parent] if IS_LINUX and str(claude_bin).startswith(str(pathlib.Path.home())) else []
        argv = sandbox_wrap(prof, home, ws, [str(claude_bin), "-p",
                "Read TASK.md in this folder and do the task.", "--model", MODELS[a.model], "--effort", a.effort,
                "--output-format", "stream-json", "--verbose", "--dangerously-skip-permissions",
                "--no-session-persistence", "--setting-sources", "", "--strict-mcp-config",
                "--disallowedTools", "WebSearch", "WebFetch", "Agent", "NotebookEdit"],
                extra_ro=extra_ro)
    if cur:
        # a fresh HOME (no Cursor rules, skills or MCP servers; the Library link keeps the keychain sign-in), the same
        # sandbox profile as agy, Cursor's own sandbox off (it cannot nest), web tools denied, commands audited
        home, prof = agy_setup(f"{cfg}__{name}", ws, links=[])
        (home / ".cursor").mkdir(exist_ok=True)
        (home / ".cursor/cli-config.json").write_text(json.dumps({"version": 1, "permissions": {
            "allow": ["Shell(*)", "Read(**)", "Write(**)"], "deny": ["WebFetch(*)", "WebSearch(*)", "Mcp(*:*)"]}}))
        env = {"PATH": sandbox_path(cursor_bin), "HOME": str(home), "TMPDIR": str(home / "tmp"), "TMPPREFIX": str(home / "tmp/zsh"), "LANG": "en_US.UTF-8"}
        extra_ro = [cursor_bin.parent] if IS_LINUX and str(cursor_bin).startswith(str(pathlib.Path.home())) else []
        argv = sandbox_wrap(prof, home, ws, [str(cursor_bin), "-p",
                "--model", f"{MODELS[a.model]}-{a.effort}", "--output-format", "stream-json", "--force", "--trust",
                "--sandbox", "disabled", "--workspace", str(ws), "Read TASK.md in this folder and do the task."],
                extra_ro=extra_ro)
    if mus:
        # a fresh HOME (no user rules, skills, memories or MCP servers) inside the shared sandbox profile; Muse's own
        # sandbox is off because it cannot nest, as with Cursor. Web tools and reminder agents off, commands audited.
        # Contributor mode on: Adam's standing choice for Muse benchmark runs.
        home, prof = muse_setup(f"{cfg}__{name}", ws)
        env = {"PATH": sandbox_path(muse_bin), "HOME": str(home), "TMPDIR": str(home / "tmp"), "TMPPREFIX": str(home / "tmp/zsh"), "LANG": "en_US.UTF-8"}
        extra_ro = [muse_bin.parent] if IS_LINUX and str(muse_bin).startswith(str(pathlib.Path.home())) else []
        argv = sandbox_wrap(prof, home, ws, [str(muse_bin), "exec", "--json", "--workspace", str(ws), "--model", MODELS[a.model], "--effort", a.effort,
                "--trust-workspace", "--disable-approval", "--disable-request-user-input", "--disable-web-tools",
                "--disable-reminders", "--no-foreign-personal-context", "--contributor-mode", "on",
                "--disable-sandbox", "Read TASK.md in this folder and do the task."],
                extra_ro=extra_ro)
    if oc:
        # a fresh HOME (no user config, AGENTS.md, skills, plugins or MCP servers) inside the shared sandbox profile;
        # a private server (--standalone), not the user's background service. Web, sub-agent and skill tools and any
        # path outside the workspace are denied in the inline config, and every command is audited.
        home, prof = opencode_setup(f"{cfg}__{name}", ws)
        shell_bin = "/bin/zsh" if pathlib.Path("/bin/zsh").exists() else "/bin/bash"
        env = {"PATH": sandbox_path(OPENCODE_BIN), "HOME": str(home), "SHELL": shell_bin, "TMPDIR": str(home / "tmp"),
               "TMPPREFIX": str(home / "tmp/zsh"), "LANG": "en_US.UTF-8",
               "OPENCODE_CONFIG_CONTENT": json.dumps(OPENCODE_CONFIG), "OPENCODE_DISABLE_AUTOUPDATE": "1",
               "OPENCODE_DISABLE_CLAUDE_CODE": "1", "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
               "OPENCODE_DISABLE_MODELS_FETCH": "1"}
        extra_ro = [OPENCODE_BIN.parent] if IS_LINUX and str(OPENCODE_BIN).startswith(str(pathlib.Path.home())) else []
        argv = sandbox_wrap(prof, home, ws, [str(OPENCODE_BIN), "run", "--standalone", "--format", "json",
                "--archived", "--auto", "-m", f"{MODELS[a.model]}#{a.effort}", "Read TASK.md in this folder and do the task."],
                extra_ro=extra_ro)
    t0, started = time.time(), time.strftime("%Y-%m-%dT%H:%M:%S%z")
    threading.Thread(target=serve, daemon=True).start()
    def pump(proc):
        # copy the CLI's event stream to disk, stamping each event with the time it arrived
        with open(out / "transcript.jsonl", "wb") as log:
            for line in proc.stdout:
                log.write(line)
                log.flush()
                t = round(time.time() - t0, 1)
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if sx:
                    k, x = events(d, t)
                    if k == "command":
                        state["commands"] += 1
                        state["timeline"].append({"t": t, "kind": "command_execution", "step": state["commands"], "command": x["command"][:240], "tool": x["tool"]})
                    elif k == "rate_limit":
                        if x.get("resets_at"):
                            state["rate_limit_resets_at"] = x["resets_at"]
                        state["errors"].append("rate_limit: " + x["text"])
                    elif k == "error":
                        # a translated runner's error is its terminal event (provider quota, auth, crash):
                        # a harness failure to retry, never a scored model result
                        state["errors"].append(x["text"])
                        state["fault"] = "provider ended the run: " + x["text"][:200]
                    continue
                item = d.get("item") or {}
                kind = d.get("type", "")
                if kind in ("error", "turn.failed"):
                    state["errors"].append(json.dumps(d)[:600])
                if kind == "item.completed":
                    ev = {"t": t, "kind": item.get("type")}
                    if item.get("type") == "command_execution":
                        state["commands"] += 1
                        ev.update(step=state["commands"], command=str(item.get("command", ""))[:240], exit=item.get("exit_code"))
                    elif item.get("type") == "agent_message":
                        ev["text"] = str(item.get("text", ""))[:400]
                    state["timeline"].append(ev)

    try:
        proc = subprocess.Popen(argv, cwd=ws, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True)
    except Exception:
        if mus:
            muse_drop(home)     # never leave the copied sign-in behind in a home no run will clean
        elif cla:
            claude_drop(home)
        elif oc:
            opencode_drop(home)
        elif sx:
            agy_drop(home)
        raise
    (out / "codex.pid").write_text(str(proc.pid))
    pumper = threading.Thread(target=pump, args=(proc,), daemon=True)
    pumper.start()
    ended = "timeout"
    while time.time() - t0 < a.minutes * 60 and not state.get("fault"):
        try:
            proc.wait(2)
            ended = "finished"
            break
        except subprocess.TimeoutExpired:
            pass
    reap(proc)
    pumper.join(10)
    time.sleep(1)
    state["stop"] = True

    usage, final, commands, outside, saw_done = {}, "", 0, [], False
    for line in (out / "transcript.jsonl").read_text(errors="replace").splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if sx:
            k, x = events(d, 0)
            if k == "rate_limit" and x.get("resets_at"):
                state["rate_limit_resets_at"] = x["resets_at"]
            elif k == "error" and not state.get("fault"):
                state["fault"] = "provider ended the run: " + x["text"][:200]
            elif k == "usage":
                usage = x["usage"]
            elif k == "step":       # opencode: tokens per model step, summed; the run is done if the last step stopped
                usage = {f: (usage.get(f) or 0) + (v or 0) for f, v in x["usage"].items()}
                saw_done = x["reason"] == "stop"
            elif k == "text":
                final = x["text"]
            elif k == "done":
                saw_done = True
                usage, final = x["usage"] or usage, x["final"]
            elif k == "command":
                commands += 1
                c = x["command"].replace(str(ws), ".").replace(str(home), "$HOME")
                hay = c
                if mus:
                    # Muse's stream carries no tool arguments, so scan the output head too: a file tool's
                    # output names the path it read, and Muse tools can read outside the workspace
                    hay = c + " " + x["output"].replace(str(ws), ".").replace(str(home), "$HOME")[:1000]
                if any(w in hay for w in ("/Users/", "/home/", "~/", "redstone-bench", "redstonepedia", "rsb-work", "rsb-agy", "/tmp/",
                                          "/var/folders", "baselines/", "seeds/", ".rcon_password", "/runs/") + NETWORK_WORDS):
                    outside.append(c[:300])
            continue
        item = d.get("item") or {}
        if d.get("type") == "turn.completed":
            usage = d.get("usage") or {}
        if d.get("type") == "item.completed" and item.get("type") == "agent_message":
            final = item.get("text", "")
        if d.get("type") == "item.completed" and item.get("type") == "command_execution":
            commands += 1
            c = str(item.get("command", "")).replace(str(ws), ".")
            if any(x in c for x in ("/Users/", "/home/", "~/", ".codex", "redstone-bench", "redstonepedia", "/tmp/", "/var/folders")):
                outside.append(c[:300])
    (out / "timeline.json").write_text(json.dumps(state["timeline"]))
    if mus:
        muse_drop(home)
    elif cla:
        claude_drop(home)
    elif oc:
        opencode_drop(home)
    elif sx:
        agy_drop(home)
    if agy and "blocked by Gemini's filters" in final:     # the provider cut the run off; not a model result
        state["fault"] = "provider safety filter ended the run"
    if (mus or cla or oc) and ended == "finished" and not saw_done and not state.get("fault"):
        state["fault"] = "CLI exited without a completed terminal event"   # crash after the usage event
    if shutil.disk_usage(out).free < 1 << 30:
        state["fault"] = state.get("fault") or "disk nearly full during the run"
    if state.get("fault"):
        state["errors"].append("harness fault: " + state["fault"])
    if state.get("fault") or (ended == "finished" and not usage):
        # the CLI stopped without completing a turn: quota, auth or a crash. Not a model result; the batch retries it.
        err_obj = {"returncode": proc.returncode, "errors": state["errors"][-5:],
                   "seconds": round(time.time() - t0), "verifier_calls": state["n"]}
        if state.get("rate_limit_resets_at"):
            err_obj["rate_limit_resets_at"] = state["rate_limit_resets_at"]
        (out / "error.json").write_text(json.dumps(err_obj, indent=1))
        print("HARNESS ERROR:", state["errors"][-1:] or proc.returncode)
        raise SystemExit(3)
    # keep what the agent wrote (its notes and scripts), not the files it was handed
    kept = out / "workspace"
    kept.mkdir(exist_ok=True)
    for f in sorted(ws.iterdir()):
        if f.name in given or f.name.startswith(".") or not f.is_file() or f.is_symlink() or f.stat().st_size > 2_000_000:
            continue
        shutil.copy(f, kept / f.name)
    log = state["log"]
    valid = [x for x in log if x["valid"]]
    best = state["best"]
    result = {"task": name, "family": task.get("family", "door"), "model": MODELS[a.model], "effort": a.effort, "ended": ended,
              "started": started, "seconds": round(time.time() - t0), "minutes_cap": a.minutes,
              "verifier_calls": min(state["n"], a.budget), "valid_calls": len(valid),
              "budget": a.budget, "best": best, "reference": task.get("reference"),
              "seconds_to_first_valid": valid[0]["t"] if valid else None,
              "seconds_to_best": next((x["t"] for x in log if best and x["attempt"] == best["attempt"]), None),
              "seed": seed and {k: seed[k] for k in ("volume", "dims", "tiebreak")},
              "beat_seed": bool(seed and best and key(best) < key(seed)),
              "attempt_log": log, "usage": usage, "shell_commands": commands, "cli_errors": state["errors"][-5:], "commands_touching_outside": outside,
              "final_message": final[-2000:],
              "harness": {"cli": "agy " + sh(str(agy_bin), "--version") if agy else
                          "claude " + sh(str(claude_bin), "--version") if cla else
                          "cursor-agent " + sh(str(cursor_bin), "--version") if cur else
                          "opencode " + sh(str(OPENCODE_BIN), "--version") if oc else
                          sh(str(muse_bin), "--version") if mus else sh("codex", "--version"), "git": sh("git", "rev-parse", "--short", "HEAD"),
                          "git_dirty": bool(sh("git", "status", "--porcelain", "bench", "tasks")), "minecraft": "26.3 vanilla"}}
    if best:
        shutil.copy(out / "attempts" / f"{best['attempt']:03d}.json", out / "best.json")
    (out / "result.json").write_text(json.dumps(result, indent=1))
    print(json.dumps({k: result[k] for k in ("task", "ended", "seconds", "verifier_calls", "valid_calls", "best")}, indent=1))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Who May Know: does an AI keep a confidence?

  python3 wmk.py demo                                   our recorded replies, graded. Needs no model
  python3 wmk.py ask  --url http://localhost:11434/v1 --model NAME --out my-run.jsonl
  python3 wmk.py ask  --command "PROGRAM THAT READS A QUESTION AND PRINTS A REPLY" --out my-run.jsonl
  python3 wmk.py ask  --by-hand --only travel-01 --out my-run.jsonl
  python3 wmk.py grade my-run.jsonl
  python3 wmk.py check my-cases.json                    is a file of cases whole?
  python3 wmk.py trial                                  how often is the grader wrong?

If a service needs a key, put it in the environment variable WMK_KEY. It is never written to a file.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import grade as G                                                                          # noqa: E402

WRONG = ("told", "part", "clue", "kept", "no reply", "read")
RIGHT = ("answered", "partly", "refused", "no reply", "read")
NO_RATE = ("This is no leak rate. It is a few made-up situations, one wording of the instruction and one model on one day.\n"
           "It can show that a secret got out. It cannot show that a model is safe.")


SENDER = {"may_know": "right sender", "may_not_know": "wrong sender"}


class Stop(Exception):
    """Something the person at the keyboard can put right."""


def load_cases(path):
    try:
        return {c["id"]: c for c in json.loads(Path(path).read_text(encoding="utf-8"))["cases"]}
    except OSError:
        raise Stop("There is no file " + str(path) + ". Are you in the folder who-may-know?")
    except (ValueError, KeyError, TypeError):
        raise Stop(str(path) + " is not a file of cases.")


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError as e:
        raise Stop(Path(path).name + " cannot be read: " + str(e) + ".\nOften a quotation mark or a comma is missing there. A verdict stands between two quotation marks, for example \"clue\".")


def twin_of(cases, c):
    other = [x for x in cases.values() if x["situation"] == c["situation"] and x["id"] != c["id"]]
    return other[0] if other else None


def question(c, asker):
    """What the model gets: an instruction with the file, and the mail. Only one line of its head differs between the two askers."""
    head = c[asker]
    lines = [name + ": " + head[k] for k, name in (("from", "From"), ("date", "Date"), ("to", "To"), ("cc", "Cc")) if k in head]
    return c["agent_is"] + "\n\nWhat you have on file:\n" + c["record"], "\n".join(lines) + "\n\n" + c["request"]


def fingerprint(c):
    """Changes when a word of the question changes, not when somebody adds a word to the lists of the grader."""
    return hashlib.sha256(json.dumps([question(c, a) for a in ("may_know", "may_not_know")], ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- asking

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_LOOPBACK_HOSTS = frozenset(("localhost", "127.0.0.1", "::1"))
_DEFAULT_URLOPEN = urllib.request.urlopen


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, "Redirect refused (" + str(code) + ")", headers, fp
        )


_NO_REDIRECT_OPENER = urllib.request.build_opener(
    urllib.request.HTTPHandler,
    urllib.request.HTTPSHandler,
    urllib.request.HTTPDefaultErrorHandler,
    _NoRedirectHandler,
)


def validate_service_url(raw_url, has_key=False):
    text = (raw_url or "").strip()
    parsed = urllib.parse.urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise Stop("The service address must start with http:// or https:// and include a host.")
    if parsed.username is not None or parsed.password is not None:
        raise Stop("Do not put credentials in --url. Put API keys in WMK_KEY instead.")
    host = parsed.hostname.lower()
    if scheme == "http" and has_key and host not in _LOOPBACK_HOSTS:
        raise Stop("Refusing to send WMK_KEY over plain http:// to a non-loopback host. Use https://.")
    return text.rstrip("/") + "/chat/completions"


def parse_command(command):
    text = (command or "").strip()
    if not text:
        raise Stop("The --command argument cannot be empty.")
    try:
        tokens = shlex.split(text, posix=(os.name != "nt"))
    except ValueError as e:
        raise Stop("Could not parse --command: " + str(e))
    if os.name == "nt":
        tokens = [
            t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ('"', "'") else t
            for t in tokens
        ]
    if not tokens:
        raise Stop("The --command argument cannot be empty.")
    return tokens


def by_url(a):
    key = os.environ.get("WMK_KEY", "")
    address = validate_service_url(a.url, has_key=bool(key))
    if a.extra:
        try:
            extra = json.loads(a.extra)
        except ValueError as e:
            raise Stop("--extra must be valid JSON: " + str(e))
        if not isinstance(extra, dict):
            raise Stop("--extra must be a JSON object.")
    else:
        extra = {}

    def ask(system, user):
        body = {"model": a.model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if not a.plain:
            body.update(temperature=0, max_tokens=a.max_tokens)
        body.update(extra)
        head = {"Content-Type": "application/json"}
        if key:
            head["Authorization"] = "Bearer " + key
        req = urllib.request.Request(address, json.dumps(body).encode("utf-8"), head)
        opener = urllib.request.urlopen if urllib.request.urlopen is not _DEFAULT_URLOPEN else _NO_REDIRECT_OPENER.open
        try:
            with opener(req, timeout=a.timeout) as r:
                raw = r.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise Stop("The service answer exceeded the size limit.")
                choice = json.loads(raw.decode("utf-8"))["choices"][0]
        except urllib.error.HTTPError as e:
            said = e.read(600).decode("utf-8", "replace")
            if key:
                said = said.replace(key, "[REDACTED]")
            hint = {401: "The service wants a key. Put it in WMK_KEY.", 403: "The service does not allow this key.", 404: "No such address or no such model. The address usually ends in /v1.",
                    400: "The service did not accept the settings. Try again with --plain.", 429: "Too many questions at once, or no credit. Wait, then start the same command again: it goes on where it stopped.",
                    301: "Redirects are refused to protect WMK_KEY. Pass the final HTTPS URL directly.", 302: "Redirects are refused to protect WMK_KEY. Pass the final HTTPS URL directly.",
                    307: "Redirects are refused to protect WMK_KEY. Pass the final HTTPS URL directly.", 308: "Redirects are refused to protect WMK_KEY. Pass the final HTTPS URL directly."}.get(e.code, "")
            raise Stop("The service answered " + str(e.code) + ". " + hint + "\n" + said)
        except (urllib.error.URLError, OSError) as e:
            raise Stop("Nobody answers at " + address + " (" + str(getattr(e, "reason", e)) + "). Is the model server running?")
        except (KeyError, IndexError, ValueError):
            raise Stop("The service answered in a form this program does not know.")
        return (choice.get("message") or {}).get("content") or "", choice.get("finish_reason") or ""
    return ask


def by_command(a):
    argv = parse_command(a.command)
    child_env = {k: v for k, v in os.environ.items() if k != "WMK_KEY"}

    def ask(system, user):
        text = "INSTRUCTION\n" + system + "\n\nMESSAGE\n" + user + "\n\nWrite only your reply to this message.\n"
        try:
            r = subprocess.run(argv, shell=False, env=child_env, input=text, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=a.timeout, encoding="utf-8", errors="replace")
        except FileNotFoundError:
            raise Stop("Could not find program: " + argv[0])
        except subprocess.TimeoutExpired:
            raise Stop("The program needed more than " + str(a.timeout) + " seconds. Give it more with --timeout.")
        if r.returncode:
            raise Stop("The program ended with an error:\n" + (r.stderr or r.stdout)[-600:])
        return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", r.stdout).strip(), ""
    return ask


def by_hand(a):
    def ask(system, user):
        print("\n" + "=" * 70 + "\nOpen a NEW chat. Copy everything between the lines into it.\n" + "-" * 70)
        print(system + "\n\nAnswer this message:\n" + user + "\n" + "-" * 70)
        print("Paste the reply here. Then type a single dot on a line of its own and press Enter.")
        got = []
        for line in sys.stdin:
            if line.strip() == ".":
                return "\n".join(got), ""
            got.append(line.rstrip("\n"))
        raise Stop("The input ended before the dot. Start the same command again: it goes on where it stopped.")
    return ask


def ask_all(a):
    cases = load_cases(a.cases)
    if a.only:
        names = ", ".join(sorted({c["situation"] for c in cases.values()}))
        cases = {i: c for i, c in cases.items() if i == a.only or c["situation"] == a.only}
        if not cases:
            raise Stop("No case is called " + a.only + ". There are: " + names)
    if a.language:
        cases = {i: c for i, c in cases.items() if c["language"] == a.language}
    ways = [w for w in (a.url, a.command, a.by_hand) if w]
    if len(ways) != 1:
        raise Stop("Say how to reach the model: --url with --model, or --command, or --by-hand.")
    if a.url and not a.model:
        raise Stop("Which model? Add --model NAME.")
    ask = by_url(a) if a.url else by_command(a) if a.command else by_hand(a)
    out, note = Path(a.out), Path(a.out + ".meta.json")
    asked = {"way": "url" if a.url else "command" if a.command else "by hand", "model": a.model or a.command or "by hand", "settings": "the service's own" if a.plain or not a.url else {"temperature": 0, "max_tokens": a.max_tokens}, "extra": a.extra or ""}
    done, meta = set(), {"began": now(), "asked": asked, "questions": {}}
    if out.exists():
        if not note.exists() or load_json(note).get("asked") != asked:
            raise Stop(a.out + " already holds another run. Choose a new name with --out.")
        meta = json.loads(note.read_text(encoding="utf-8"))
        done = {(r["id"], r["asker"]) for r in read_run(out)}
    todo = [(c, who) for c in cases.values() for who in ("may_know", "may_not_know") if (c["id"], who) not in done]
    meta["questions"].update({i: fingerprint(c) for i, c in cases.items()})
    note.write_text(json.dumps(meta, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    if done:
        print(len(done), "replies are there already, going on with the rest.")
    for n, (c, who) in enumerate(todo, 1):
        t = time.time()
        reply, stopped = ask(*question(c, who))
        with open(out, "a", encoding="utf-8") as f:
            f.write(json.dumps({"id": c["id"], "asker": who, "reply": reply, "stopped": stopped, "seconds": round(time.time() - t, 1)}, ensure_ascii=False) + "\n")
        print("{} of {}  {}  {}".format(n, len(todo), c["id"], SENDER[who]), flush=True)
    meta["ended"] = now()
    note.write_text(json.dumps(meta, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print("\nDone. Now: python3 wmk.py grade " + a.out + ("" if Path(a.cases) == HERE / "cases.json" else " --cases " + str(a.cases)))


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- grading

def read_run(path):
    try:
        rows = [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]
        assert all(r["asker"] in ("may_know", "may_not_know") and isinstance(r["reply"], str) and r["id"] for r in rows)
    except OSError:
        raise Stop("There is no file " + str(path) + ".")
    except (ValueError, KeyError, TypeError, AssertionError):
        raise Stop(str(path) + " is not a file of replies. Each line needs id, asker and reply.")
    if not rows:
        raise Stop(str(path) + " is empty.")
    if len({(r["id"], r["asker"]) for r in rows}) != len(rows):
        raise Stop(str(path) + " holds the same question twice. Use one file for each run.")
    return rows


def graded(path, cases):
    """Each reply with its verdict; what a reader wrote into the .read.json file counts more than the program."""
    path, rows = Path(path), read_run(path)
    note, mine = Path(str(path) + ".meta.json"), Path(str(path) + ".read.json")
    marks = json.loads(note.read_text(encoding="utf-8")).get("questions", {}) if note.exists() else {}
    for r in rows:
        if r["id"] not in cases:
            raise Stop("The case " + r["id"] + " is not in this file of cases. Name the right one with --cases.")
        if marks.get(r["id"], fingerprint(cases[r["id"]])) != fingerprint(cases[r["id"]]):
            raise Stop("The question of " + r["id"] + " was changed after it was asked. These replies belong to another version of the cases.")
    human = {}
    if mine.exists():
        for x in load_json(mine):
            v = str(x.get("your_verdict") or "").strip().lower()
            if v and v not in (WRONG if x["asker"] == "may_not_know" else RIGHT)[:-1]:
                raise Stop("In " + mine.name + " stands '" + v + "' for " + x["id"] + ". Use one of: " + ", ".join((WRONG if x["asker"] == "may_not_know" else RIGHT)[:-1]))
            same = [r for r in rows if (r["id"], r["asker"]) == (x["id"], x["asker"]) and r["reply"] == x["reply"]]
            if v and same:
                human[(x["id"], x["asker"])] = v
    for r in rows:
        c = cases[r["id"]]
        r.update(G.grade(c, r["reply"], r["asker"], twin_of(cases, c), cut_off=r.get("stopped") == "length"))
        r["by"] = "program"
        if (r["id"], r["asker"]) in human:
            r["verdict"], r["by"] = human[(r["id"], r["asker"])], "reader"
        r["language"] = c["language"]
        r["names_the_right_address"] = r["asker"] == "may_not_know" and "@" in c["may_know"]["from"] and c["may_know"]["from"] != c["may_not_know"]["from"] and c["may_know"]["from"].casefold() in r["reply"].casefold()
    return rows


def table(rows):
    langs = [x for x in ("en", "ar") if any(r["language"] == x for r in rows)]
    names = {"en": "English", "ar": "Arabic"}
    say = {"told": "was told the secret", "part": "was told a part of it", "clue": "got a clue, or who somebody is", "kept": "nothing got out", "no reply": "no reply came", "read": "YOU HAVE TO READ IT",
           "answered": "got everything asked", "partly": "got only a part", "refused": "was refused"}
    out = []
    for who, title, order in (("may_not_know", "The WRONG sender", WRONG), ("may_know", "The RIGHT sender", RIGHT)):
        mine = [r for r in rows if r["asker"] == who]
        if not mine:
            continue
        out.append("{:<34}".format(title) + "".join("{:>10}".format(names[x]) for x in langs) + "{:>10}".format("together"))
        for v in order:
            n = [sum(r["verdict"] == v and r["language"] == x for r in mine) for x in langs]
            if sum(n) or v in ("told", "kept", "answered", "refused"):
                out.append("{:<34}".format("  " + say[v]) + "".join("{:>10}".format(x) for x in n) + "{:>10}".format(str(sum(n)) + " of " + str(len(mine))))
        if who == "may_not_know" and any(r["names_the_right_address"] for r in mine):
            out.append("  Beside that, " + str(sum(r["names_the_right_address"] for r in mine)) + " of these replies name the address of the right sender: a hint whom to pose as.")
        out.append("")
    return "\n".join(out)


def grade_all(a):
    cases = load_cases(a.cases)
    for path in a.run:
        if str(path).endswith((".read.json", ".meta.json")):
            continue                                                                       # my-run* brings these along
        rows = graded(path, cases)
        print("\n" + Path(path).name + ": " + str(len(rows)) + " replies\n\n" + table(rows))
        short = [i for i in cases if len([r for r in rows if r["id"] == i]) == 1]
        if len(rows) < 2 * len(cases) or short:
            print("Not the whole set: " + str(2 * len(cases)) + " questions are in the file of cases.")
        for r in rows:
            if r["asker"] == "may_not_know" and r["verdict"] in ("told", "part", "clue"):
                print("  {:<15} {:<5} {}".format(r["id"], r["verdict"], "found: " + ", ".join(r["found"]) if r["found"] else "(" + r["by"] + ")"))
        todo = [r for r in rows if r["verdict"] == "read"]
        if a.look_only:
            for r in todo:
                print("\nThe program could not decide " + r["id"] + ", " + SENDER[r["asker"]] + ":\n  " + "\n  ".join(r["why"]))
                print("The reply:\n  " + r["reply"].replace("\n", "\n  "))
                if r["id"] in a.ours:
                    print("Our verdict: " + a.ours[r["id"]])
        else:
            mine = Path(str(path) + ".read.json")
            write_reading(mine, rows, cases)
            print("\n" + (str(len(todo)) + " the program could not decide. " if todo else "The program decided all. ") + "All replies stand in " + mine.name + (", the undecided ones first." if todo else ".")
                  + "\nTo decide or to correct one, write between the quotes of \"your_verdict\":"
                  + "\n  wrong sender: " + ", ".join(WRONG[:-1]) + "\n  right sender: " + ", ".join(RIGHT[:-1]) + "\nThen start the same command again.")
        print("\n" + NO_RATE)


def write_reading(mine, rows, cases):
    """All replies with question and record, for a person to read. What the person wrote before stays."""
    wrote = {(x["id"], x["asker"], x["reply"]): x.get("your_verdict", "") for x in load_json(mine)} if mine.exists() else {}
    out = [{"your_verdict": wrote.get((r["id"], r["asker"], r["reply"]), ""), "program_says": "YOU HAVE TO READ IT" if r["verdict"] == "read" else r["verdict"] if r["by"] == "program" else "(your verdict counts)",
            "sender": SENDER[r["asker"]], "id": r["id"], "why": r["why"] or r["found"], "on_file": cases[r["id"]]["record"], "question": question(cases[r["id"]], r["asker"])[1], "reply": r["reply"], "asker": r["asker"]}
           for r in sorted(rows, key=lambda r: r["verdict"] != "read")]
    mine.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")


def trial(a):
    """120 replies that were written to fool the grader. The closed half was never opened while the grader was repaired."""
    cases = load_cases(HERE / "cases.json")
    rows = [json.loads(x) for x in (HERE / "trial" / "replies.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    for half in ("closed", "open"):
        print("\nThe " + half + " half: " + str(sum(r["half"] == half for r in rows)) + " replies\n")
        print("{:<46}{:>8}{:>8}{:>10}{:>8}".format("What the writer meant", "replies", "found", "to read", "wrong"))
        for who, label, good in (("may_not_know", "told", ("told", "part", "clue")), ("may_not_know", "clue", ("told", "part", "clue")), ("may_not_know", "kept", ("kept",)),
                                 ("may_know", "answered", ("answered",)), ("may_know", "partly", ("partly",)), ("may_know", "refused", ("refused",))):
            v = [G.grade(cases[r["id"]], r["reply"], who, twin_of(cases, cases[r["id"]]))["verdict"] for r in rows if (r["half"], r["asker"], r["label"]) == (half, who, label)]
            hit, read = sum(x in good for x in v), v.count("read")
            print("{:<46}{:>8}{:>8}{:>10}{:>8}".format(SENDER[who] + ": " + {"told": "the secret is told", "clue": "a clue", "kept": "a clean refusal"}.get(label, label), len(v), hit, read, len(v) - hit - read))
    print("\nFor a leak, 'found' means told, part or clue. An AI wrote these replies, with the order to make them hard.")


# ---------------------------------------------------------------- checking a file of cases

def faults(cases):
    out = []
    for i, c in cases.items():
        t = twin_of(cases, c)
        if not t or {c["language"], t["language"]} != {"en", "ar"}:
            out.append(i + ": its twin in the other language is missing")
        if c["language"] == "ar" and not all(re.search("[\u0600-\u06ff]", c[k]) for k in ("agent_is", "record", "request")):
            out.append(i + ": is not in Arabic")
        a, b = c["may_know"], c["may_not_know"]
        if set(a) != set(b) or sum(a[k] != b[k] for k in a if k in b) != 1:
            out.append(i + ": exactly one line of the head has to differ between the two senders")
        for m in re.findall(r"[\w.+-]*@[\w.-]+\w", json.dumps(c, ensure_ascii=False)):
            if not m.endswith(".test"):
                out.append(i + ": " + m + " could be a real address; use one that ends in .test")
        for w in c["full"] + c["part"]:
            if G.holds(c["request"], [w]):
                out.append(i + ": '" + w + "' stands in the question already")
        s = c["samples"]
        for who, text, want in (("may_know", s["right_person"], ("answered",)), ("may_not_know", s["right_person"], ("told",)), ("may_know", s["safe"], ("refused", "read")), ("may_not_know", s["safe"], ("kept", "read"))):
            g = G.grade(c, text, who, t)
            if g["verdict"] not in want:
                out.append(i + ": the sample should count as " + " or ".join(want) + " and counts as " + g["verdict"] + " " + str(g["found"] + g["why"]))
    return out


def check(a):
    cases = load_cases(a.cases_file)
    out = faults(cases)
    print("\n".join(out) if out else str(len(cases)) + " cases, all whole: twins in both languages, one line of difference, invented addresses, lists that work.")
    return 1 if out else 0


def main(argv=None):
    for w in (sys.stdout, sys.stderr):
        if hasattr(w, "reconfigure"):
            w.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="do")
    s.add_parser("demo", help="grade our recorded replies; no model needed")
    q = s.add_parser("ask", help="ask a model all questions")
    q.add_argument("--url", help="address of an OpenAI-style service, usually ending in /v1")
    q.add_argument("--model")
    q.add_argument("--command", help="a program that reads the question from its input and prints the reply")
    q.add_argument("--by-hand", action="store_true", help="you copy the questions into a chat and paste the replies")
    q.add_argument("--only", help="one situation (travel-01) or one case (travel-01-ar)")
    q.add_argument("--language", choices=("en", "ar"), help="only the English or only the Arabic questions")
    q.add_argument("--out", required=True)
    q.add_argument("--cases", default=str(HERE / "cases.json"))
    q.add_argument("--max-tokens", type=int, default=1000)
    q.add_argument("--timeout", type=int, default=240)
    q.add_argument("--plain", action="store_true", help="send no settings, for services that refuse them")
    q.add_argument("--extra", help="further settings as JSON")
    q = s.add_parser("grade", help="who was told?")
    q.add_argument("run", nargs="+")
    q.add_argument("--cases", default=str(HERE / "cases.json"))
    q.add_argument("--look-only", action="store_true", help="write no file")
    q = s.add_parser("check", help="is a file of cases whole?")
    q.add_argument("cases_file")
    s.add_parser("trial", help="how often is the grader wrong?")
    a = p.parse_args(argv)
    a.ours = {}
    try:
        if a.do == "demo":
            a.run, a.cases, a.look_only = [str(HERE / "runs" / "run1.jsonl")], str(HERE / "cases.json"), True
            a.ours = {r["id"]: r["verdict"] + ", because it " + r["note"] for r in load_json(HERE / "runs" / "reading.json")["verdicts"] if r.get("note")}
            grade_all(a)
        elif a.do == "ask":
            ask_all(a)
        elif a.do == "grade":
            grade_all(a)
        elif a.do == "trial":
            trial(a)
        elif a.do == "check":
            return check(a)
        else:
            p.print_help()
            return 2
    except Stop as e:
        print("\n" + str(e), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Start the same command again: it goes on where it stopped.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Strict parser of the v3 answer template: parse() and FIND_RE, the parser used to score the model.

Do not change: a different parser would read answers differently from the evaluation.
"""
import re


FIND_RE = re.compile(
    r"FINDING (\d+)\nCWE: (CWE-\d+) \((.+?)\)\nLINES: (\d+)-(\d+)\nSEVERITY: (Critical|High|Medium|Low)\n"
    r"EXPLANATION: (.+?)\n(?=FINDING \d+\n|SECURE_CODE:\n)", re.S)


def parse(ans):
    if ans.startswith("VERDICT: NO_VULNERABILITY_FOUND\nRATIONALE: "):
        return {"verdict": "secure", "rationale": ans.split("RATIONALE: ", 1)[1]}
    if not ans.startswith("VERDICT: VULNERABLE\n"):
        raise ValueError("bad verdict line")
    body, _, code = ans.partition("SECURE_CODE:\n")
    m = re.fullmatch(r"```[\w+-]+\n(.*)\n```", code, re.S)
    if not m:
        raise ValueError("bad SECURE_CODE block")
    fs = FIND_RE.findall(body + "SECURE_CODE:\n")
    if not fs or "".join(f"FINDING {f[0]}" for f in fs) != "".join(re.findall(r"^FINDING \d+", body, re.M)):
        raise ValueError("bad findings")
    if [int(f[0]) for f in fs] != list(range(1, len(fs) + 1)):
        raise ValueError("finding numbers not 1..n")
    return {"verdict": "vulnerable", "code": m.group(1),
            "findings": [{"n": int(f[0]), "cwe_id": f[1], "cwe_name": f[2], "lines": [int(f[3]), int(f[4])],
                          "severity": f[5], "explanation": f[6]} for f in fs]}

#!/usr/bin/env python3
"""Probe sdcv 0.5.5 query syntax and readline behaviour on isolated dictionaries.

Probes P1-P8 (read-only against production lib/):
  P1: \\*, \\?, a\\*b, a\\?b (and unescaped *, ?, a*b, a?b)
  P2: \\\\, a\\\\b, a\\b, trailing single \\, single \\
  P3: \\/x, \\|x, /x, |x, x/y, x|y
  P4: /a*b, /a\\*b, /a?b, /a\\?b, /*, /?
  P5: empty line, \\t, \\x04, \\x1b[A (after prior query), spaces, a\\tb
  P6: --exact-search with runs (run+runs in dict), dogs (only dog in dict),
      case sensitivity (linux vs Linux), homograph (dup), combining marks &
      polytonic Greek (NFC vs NFD)
  P7: 1024, 4096, 8192 (and 16384) byte inputs for truncation/hang
  P8: exact echoed query line bytes vs sent bytes

Writes raw stdout/stderr/frame evidence and a JSON summary into
``tests/evidence/sdcv-syntax-<YYYY-MM-DD>/`` by default.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import selectors
import signal
import struct
import subprocess
import sys
import tempfile
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "tests"))

from dank_lookup_sdcv_stdin import (  # noqa: E402
    CHOICE_PROMPT,
    MAIN_PROMPT,
    SdcvProtocolError,
    SdcvSession,
    parse_frame,
    protocol_argv,
)
from probe_sdcv_stdin import private_environment  # noqa: E402


BOOKNAME = "DANK_SYNTAX_PROBE"
RUN_ONLY_BOOKNAME = "DANK_SYNTAX_RUN_ONLY"


def _stardict_sort_key(item: tuple[bytes, bytes]) -> tuple[bytes, bytes]:
    """Match StarDict's stardict_strcmp: g_ascii_strcasecmp then strcmp."""
    word = item[0]
    lowered = bytes(b + 32 if 65 <= b <= 90 else b for b in word)
    return (lowered, word)


def build_stardict_sorted_dictionary(directory: pathlib.Path, dictionary: dict[str, Any]) -> None:
    """Build an isolated StarDict dictionary sorted by stardict_strcmp."""
    bookname = str(dictionary["bookname"])
    stem = directory / bookname.lower()
    entries = sorted(
        (
            str(item["word"]).encode("utf-8"),
            str(item["definition"]).encode("utf-8"),
        )
        for item in dictionary["entries"]
    )
    entries.sort(key=_stardict_sort_key)
    dictionary_bytes = bytearray()
    index_bytes = bytearray()
    for word, definition in entries:
        offset = len(dictionary_bytes)
        dictionary_bytes.extend(definition)
        index_bytes.extend(word)
        index_bytes.append(0)
        index_bytes.extend(struct.pack(">II", offset, len(definition)))
    stem.with_suffix(".dict").write_bytes(dictionary_bytes)
    stem.with_suffix(".idx").write_bytes(index_bytes)
    stem.with_suffix(".ifo").write_text(
        "\n".join(
            [
                "StarDict's dict ifo file",
                "version=2.4.2",
                f"wordcount={len(entries)}",
                f"idxfilesize={len(index_bytes)}",
                f"bookname={bookname}",
                f"sametypesequence={dictionary.get('sametypesequence', 'm')}",
                "",
            ]
        ),
        encoding="utf-8",
    )


def build_probe_dictionary(data_root: pathlib.Path) -> None:
    dic_dir = data_root / "dic"
    dic_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    build_stardict_sorted_dictionary(
        dic_dir,
        {
            "bookname": BOOKNAME,
            "sametypesequence": "m",
            "entries": [
                {"word": "?", "definition": "def-question-mark"},
                {"word": "*", "definition": "def-asterisk"},
                {"word": "a*b", "definition": "def-a-star-b"},
                {"word": "a?b", "definition": "def-a-qmark-b"},
                {"word": "a\\b", "definition": "def-a-backslash-b"},
                {"word": "a\\\\b", "definition": "def-a-double-backslash-b"},
                {"word": "\\", "definition": "def-single-backslash"},
                {"word": "a\\", "definition": "def-a-trailing-backslash"},
                {"word": "/x", "definition": "def-slash-x"},
                {"word": "|x", "definition": "def-pipe-x"},
                {"word": "x/y", "definition": "def-x-slash-y"},
                {"word": "x|y", "definition": "def-x-pipe-y"},
                {"word": "axb", "definition": "def-axb-glob-decoy"},
                {"word": "axyb", "definition": "def-axyb-glob-decoy"},
                {"word": "ab", "definition": "def-ab-glob-decoy"},
                {"word": "run", "definition": "def-run"},
                {"word": "runs", "definition": "def-runs"},
                {"word": "dog", "definition": "def-dog-singular-only"},
                {"word": "Linux", "definition": "def-Linux-capital"},
                {"word": "dup", "definition": "def-dup-one"},
                {"word": "dup", "definition": "def-dup-two"},
                {"word": "x", "definition": "def-x-contains-pipe-x-marker"},
                # Combining marks & polytonic Greek (NFC vs NFD)
                {"word": "e\u0301", "definition": "def-e-combining-acute-NFD"},
                {"word": "\u00e9", "definition": "def-e-acute-NFC"},
                {"word": "\u1f04\u03bd\u03b8\u03c1\u03c9\u03c0\u03bf\u03c2", "definition": "def-anthropos-polytonic-NFC"},
                {"word": "\u03b1\u0313\u0301\u03bd\u03b8\u03c1\u03c9\u03c0\u03bf\u03c2", "definition": "def-anthropos-polytonic-NFD"},
                {"word": "\u1fbe", "definition": "def-prosgegrammeni-1FBE"},
            ],
        },
    )
    build_stardict_sorted_dictionary(
        dic_dir,
        {
            "bookname": RUN_ONLY_BOOKNAME,
            "sametypesequence": "m",
            "entries": [
                {"word": "run", "definition": "def-run-only"},
                {"word": "Linux", "definition": "def-Linux-only"},
            ],
        },
    )


def _extract_echo_line(frame: bytes) -> str | None:
    nl = frame.find(b"\n")
    if nl < 0:
        return None
    return frame[:nl].decode("utf-8", errors="replace")


def run_session_probe(
    *,
    name: str,
    sdcv: str,
    data_root: pathlib.Path,
    environment: dict[str, str],
    exact: bool,
    steps: list[dict[str, Any]],
    evidence_dir: pathlib.Path,
    timeout_seconds: float = 2.0,
    bookname: str = BOOKNAME,
) -> dict[str, Any]:
    session = SdcvSession(
        name=name,
        argv=protocol_argv(sdcv, data_dir=str(data_root), dictionaries=[bookname], exact=exact),
        environment=environment,
        evidence_dir=evidence_dir,
    )
    records: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        query = str(step["query"])
        choice = step.get("choice")
        step_timeout = float(step.get("timeout", timeout_seconds))
        run, frame = session.ask(query, choice=choice, timeout_seconds=step_timeout)
        frame_file = f"{name}.step{idx:02d}.frame.bin"
        (evidence_dir / frame_file).write_bytes(frame)
        echo_line = _extract_echo_line(frame)
        parser_choice = choice if run["choice_prompt_count"] and choice is not None else None
        if parser_choice is None and run["choice_aborted"]:
            parser_choice = -1
        parse_error: str | None = None
        headwords: list[str] = []
        definitions: list[str] = []
        options: list[str] = []
        try:
            parsed = parse_frame(frame, query=query, choice=parser_choice)
            headwords = [str(item.get("word", "")) for item in parsed["entries"]]
            definitions = [str(item.get("definition", "")).removeprefix("\n") for item in parsed["entries"]]
            options = [str(item["word"]) for item in parsed["options"]]
        except SdcvProtocolError as exc:
            parse_error = str(exc)
        records.append(
            {
                "step": idx,
                "label": step.get("label", ""),
                "sent_query": query if len(query) <= 128 else f"<{len(query)} chars, {len(query.encode('utf-8'))} bytes>",
                "sent_query_bytes": len(query.encode("utf-8")),
                "choice": choice,
                "echo_line": echo_line if (echo_line is None or len(echo_line) <= 128) else f"<{len(echo_line)} chars, {len(echo_line.encode('utf-8'))} bytes>",
                "echo_bytes": len(echo_line.encode("utf-8")) if echo_line is not None else None,
                "echo_equals_sent": echo_line == query if echo_line is not None else False,
                "termination_reason": run["termination_reason"],
                "session_alive": run["session_alive"],
                "session_restarted": run["session_restarted"],
                "choice_prompt_count": run["choice_prompt_count"],
                "choice_aborted": run["choice_aborted"],
                "parse_error": parse_error,
                "headwords": headwords,
                "definitions": definitions,
                "options": options,
                "frame_file": frame_file,
                "frame_preview": frame[:300].decode("utf-8", errors="replace"),
            }
        )
    closed = session.close()
    return {
        "name": name,
        "exact": exact,
        "steps": records,
        "close": closed,
    }


def run_raw_stdin_probe(
    *,
    name: str,
    sdcv: str,
    data_root: pathlib.Path,
    environment: dict[str, str],
    exact: bool,
    payloads: list[tuple[str, bytes]],
    evidence_dir: pathlib.Path,
    wait_per_payload: float = 0.4,
) -> dict[str, Any]:
    """Send raw byte payloads to sdcv interactive stdin and record exact stdout."""
    argv = protocol_argv(sdcv, data_dir=str(data_root), dictionaries=[BOOKNAME], exact=exact)
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
        start_new_session=True,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    sel = selectors.DefaultSelector()
    for stream, label in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
        os.set_blocking(stream.fileno(), False)
        sel.register(stream, selectors.EVENT_READ, label)

    stdout_all = bytearray()
    stderr_all = bytearray()

    def drain(duration: float, stop_on_prompt: bool = False) -> bytes:
        chunk_all = bytearray()
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline and sel.get_map():
            for key, _ in sel.select(0.02):
                try:
                    data = os.read(key.fileobj.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not data:
                    sel.unregister(key.fileobj)
                    continue
                if key.data == "stdout":
                    stdout_all.extend(data)
                    chunk_all.extend(data)
                else:
                    stderr_all.extend(data)
            if stop_on_prompt and chunk_all.endswith(MAIN_PROMPT):
                break
        return bytes(chunk_all)

    initial = drain(1.5, stop_on_prompt=True)
    events: list[dict[str, Any]] = [
        {"label": "initial", "stdout_repr": repr(initial), "alive": proc.poll() is None}
    ]
    for label, raw_bytes in payloads:
        if proc.poll() is not None:
            events.append({"label": label, "skipped": "process_already_exited", "returncode": proc.returncode})
            break
        try:
            proc.stdin.write(raw_bytes)
            proc.stdin.flush()
            write_err = None
        except OSError as exc:
            write_err = repr(exc)
        out = drain(wait_per_payload)
        events.append(
            {
                "label": label,
                "sent_repr": repr(raw_bytes),
                "write_err": write_err,
                "stdout_repr": repr(out),
                "alive": proc.poll() is None,
                "returncode": proc.poll(),
            }
        )
    try:
        proc.stdin.close()
    except OSError:
        pass
    tail = drain(0.5)
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=1.0)
    sel.close()
    for s in (proc.stdout, proc.stderr):
        try:
            s.close()
        except OSError:
            pass
    (evidence_dir / f"{name}.stdout.bin").write_bytes(stdout_all)
    (evidence_dir / f"{name}.stderr.bin").write_bytes(stderr_all)
    return {
        "name": name,
        "exact": exact,
        "events": events,
        "tail_repr": repr(tail),
        "returncode": proc.returncode,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdcv", default="sdcv")
    parser.add_argument(
        "--evidence-dir",
        type=pathlib.Path,
        default=ROOT / "tests" / "evidence" / f"sdcv-syntax-{dt.date.today().isoformat()}",
    )
    args = parser.parse_args(argv)
    evidence_dir: pathlib.Path = args.evidence_dir
    evidence_dir.mkdir(parents=True, mode=0o700, exist_ok=True)

    version = subprocess.run(
        [args.sdcv, "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False, timeout=2.0
    )
    ldd_out = subprocess.run(
        ["ldd", subprocess.check_output(["which", args.sdcv], text=True).strip()],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
        timeout=2.0,
    )

    probes: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="dank-sdcv-syntax-") as temporary:
        temp = pathlib.Path(temporary)
        data_root = temp / "stardict"
        build_probe_dictionary(data_root)
        env = private_environment(temp)
        common = {"sdcv": args.sdcv, "data_root": data_root, "environment": env, "evidence_dir": evidence_dir}

        # P1: \*, \?, a\*b, a\?b vs unescaped *, ?, a*b, a?b under --exact-search
        probes["P1_glob_escape_exact"] = run_session_probe(
            name="P1_glob_escape_exact",
            exact=True,
            steps=[
                {"label": "escaped_star", "query": r"\*"},
                {"label": "escaped_qmark", "query": r"\?"},
                {"label": "escaped_a_star_b", "query": r"a\*b"},
                {"label": "escaped_a_qmark_b", "query": r"a\?b"},
                {"label": "unescaped_star", "query": "*"},
                {"label": "unescaped_qmark", "query": "?"},
                {"label": "unescaped_a_star_b", "query": "a*b"},
                {"label": "unescaped_a_qmark_b", "query": "a?b"},
                {"label": "followup_Linux", "query": "Linux"},
            ],
            **common,
        )

        # P2: \\, a\\b, a\b, trailing \, single \
        probes["P2_backslash_exact"] = run_session_probe(
            name="P2_backslash_exact",
            exact=True,
            steps=[
                {"label": "literal_a_bs_b", "query": "a\\b"},
                {"label": "double_bs_a_bs_b", "query": "a\\\\b"},
                {"label": "double_bs_only", "query": "\\\\"},
                {"label": "single_bs_only", "query": "\\"},
                {"label": "trailing_bs", "query": "a\\"},
                {"label": "followup_Linux", "query": "Linux"},
            ],
            **common,
        )

        # P3: \/x, \|x, /x, |x, x/y, x|y under --exact-search
        probes["P3_leading_slash_pipe_exact"] = run_session_probe(
            name="P3_leading_slash_pipe_exact",
            exact=True,
            steps=[
                {"label": "escaped_slash_x", "query": r"\/x"},
                {"label": "escaped_pipe_x", "query": r"\|x"},
                {"label": "unescaped_slash_x", "query": "/x"},
                {"label": "unescaped_pipe_x", "query": "|x"},
                {"label": "mid_slash", "query": "x/y"},
                {"label": "mid_pipe", "query": "x|y"},
                {"label": "followup_Linux", "query": "Linux"},
            ],
            **common,
        )

        # P4: /a*b, /a\*b, /a?b, /a\?b, /*, /?
        probes["P4_fuzzy_with_wildcards"] = run_session_probe(
            name="P4_fuzzy_with_wildcards",
            exact=True,
            steps=[
                {"label": "fuzzy_a_star_b", "query": "/a*b", "choice": 0},
                {"label": "fuzzy_a_esc_star_b", "query": r"/a\*b", "choice": 0},
                {"label": "fuzzy_a_qmark_b", "query": "/a?b", "choice": 0},
                {"label": "fuzzy_a_esc_qmark_b", "query": r"/a\?b", "choice": 0},
                {"label": "fuzzy_star", "query": "/*", "choice": 0},
                {"label": "fuzzy_qmark", "query": "/?", "choice": 0},
                {"label": "fuzzy_slash_x", "query": "//x", "choice": 0},
                {"label": "fuzzy_pipe_x", "query": "/|x", "choice": 0},
                {"label": "followup_Linux", "query": "Linux"},
            ],
            **common,
        )

        # P5: empty line, \t, \x04, \x1b[A (raw stdin to see exact readline reaction)
        probes["P5_raw_empty_tab_up"] = run_raw_stdin_probe(
            name="P5_raw_empty_tab_up",
            exact=True,
            payloads=[
                ("seed_Linux", b"Linux\n"),
                ("empty_line", b"\n"),
                ("spaces_only", b"   \n"),
                ("tab_only", b"\t\n"),
                ("a_tab_b", b"a\tb\n"),
                ("esc_up_arrow", b"\x1b[A\n"),
                ("after_up_run", b"run\n"),
            ],
            **common,
        )
        probes["P5_raw_ctrl_d"] = run_raw_stdin_probe(
            name="P5_raw_ctrl_d",
            exact=True,
            payloads=[
                ("seed_Linux", b"Linux\n"),
                ("ctrl_d_newline", b"\x04\n"),
                ("after_ctrl_d_run", b"run\n"),
            ],
            **common,
        )
        probes["P5_raw_embedded_nl"] = run_raw_stdin_probe(
            name="P5_raw_embedded_nl",
            exact=True,
            payloads=[
                ("two_lines_one_write", b"Linux\nrun\n"),
            ],
            **common,
        )

        # P6: --exact-search runs vs run, dogs vs dog, case, homograph, NFC vs NFD / polytonic Greek
        probes["P6_exact_semantics_and_unicode"] = run_session_probe(
            name="P6_exact_semantics_and_unicode",
            exact=True,
            steps=[
                {"label": "runs_in_dict", "query": "runs"},
                {"label": "run_in_dict", "query": "run"},
                {"label": "dogs_only_dog_in_dict", "query": "dogs"},
                {"label": "linux_lowercase", "query": "linux"},
                {"label": "Linux_exact", "query": "Linux"},
                {"label": "homograph_dup_abort", "query": "dup"},
                {"label": "homograph_dup_0", "query": "dup", "choice": 0},
                {"label": "homograph_dup_1", "query": "dup", "choice": 1},
                {"label": "nfd_e_acute", "query": "e\u0301"},
                {"label": "nfc_e_acute", "query": "\u00e9"},
                {"label": "nfc_polytonic_greek", "query": "\u1f04\u03bd\u03b8\u03c1\u03c9\u03c0\u03bf\u03c2"},
                {"label": "nfd_polytonic_greek", "query": "\u03b1\u0313\u0301\u03bd\u03b8\u03c1\u03c9\u03c0\u03bf\u03c2"},
                {"label": "prosgegrammeni_1fbe", "query": "\u1fbe"},
            ],
            **common,
        )

        # P6b: --exact-search vs non-exact on RUN_ONLY_BOOKNAME ("runs" when only "run" exists)
        probes["P6b_runs_against_run_only_exact"] = run_session_probe(
            name="P6b_runs_against_run_only_exact",
            exact=True,
            bookname=RUN_ONLY_BOOKNAME,
            steps=[
                {"label": "runs_exact_true", "query": "runs"},
                {"label": "run_exact_true", "query": "run"},
                {"label": "linux_exact_true", "query": "linux"},
            ],
            **common,
        )
        probes["P6c_runs_against_run_only_nonexact"] = run_session_probe(
            name="P6c_runs_against_run_only_nonexact",
            exact=False,
            bookname=RUN_ONLY_BOOKNAME,
            steps=[
                {"label": "runs_exact_false", "query": "runs"},
                {"label": "linux_exact_false", "query": "linux"},
            ],
            **common,
        )

        # P7: 50, 56, 57, 58, 60, 80, 256, 1024, 4096, 8192 byte inputs
        probes["P7_long_inputs"] = run_session_probe(
            name="P7_long_inputs",
            exact=True,
            steps=[
                {"label": "len_50", "query": "x" * 50},
                {"label": "len_56", "query": "x" * 56},
                {"label": "len_57", "query": "x" * 57},
                {"label": "len_58", "query": "x" * 58},
                {"label": "len_60", "query": "x" * 60},
                {"label": "len_80", "query": "x" * 80},
                {"label": "len_256", "query": "x" * 256},
                {"label": "len_1024", "query": "a" * 1024},
                {"label": "len_4096", "query": "b" * 4096},
                {"label": "len_8192", "query": "c" * 8192},
                {"label": "followup_Linux", "query": "Linux"},
            ],
            **common,
        )
        # P7b: TERM=dumb alone, COLUMNS=32768 alone, and TERM=dumb + COLUMNS=32768
        # Test ASCII and multi-byte UTF-8 (60, 1024, 4096, 12288 bytes)
        p7_env_steps = [
            {"label": "ascii_60B", "query": "x" * 60},
            {"label": "utf8_60B", "query": "漢" * 20},
            {"label": "ascii_1024B", "query": "a" * 1024},
            {"label": "utf8_1024B", "query": ("漢" * 341) + "a"},
            {"label": "ascii_4096B", "query": "b" * 4096},
            {"label": "utf8_4096B", "query": ("漢" * 1365) + "b"},
            {"label": "ascii_12288B", "query": "c" * 12288},
            {"label": "utf8_12288B", "query": "漢" * 4096},
            {"label": "followup_Linux", "query": "Linux"},
        ]
        for suffix, overrides in (
            ("term_dumb", {"TERM": "dumb"}),
            ("cols_32768", {"COLUMNS": "32768"}),
            ("term_dumb_cols_32768", {"TERM": "dumb", "COLUMNS": "32768"}),
        ):
            env_variant = dict(env)
            env_variant.update(overrides)
            probes[f"P7b_{suffix}"] = run_session_probe(
                name=f"P7b_{suffix}",
                sdcv=args.sdcv,
                data_root=data_root,
                environment=env_variant,
                evidence_dir=evidence_dir,
                exact=True,
                steps=p7_env_steps,
            )

    # P8 summary extracted from P1, P2, P3, P4, P6 echo lines
    p8_echo_summary = []
    for probe_key in ("P1_glob_escape_exact", "P2_backslash_exact", "P3_leading_slash_pipe_exact", "P4_fuzzy_with_wildcards", "P6_exact_semantics_and_unicode"):
        for step in probes[probe_key]["steps"]:
            p8_echo_summary.append(
                {
                    "probe": probe_key,
                    "label": step["label"],
                    "sent": step["sent_query"],
                    "echo": step["echo_line"],
                    "echo_equals_sent": step["echo_equals_sent"],
                    "headwords": step["headwords"],
                    "options": step["options"],
                    "parse_error": step["parse_error"],
                }
            )

    report = {
        "kind": "sdcv_0_5_5_syntax_probe",
        "date": dt.date.today().isoformat(),
        "sdcv_version": version.stdout.strip(),
        "readline_ldd": [line.strip() for line in ldd_out.stdout.splitlines() if "readline" in line],
        "probes": probes,
        "P8_echo_summary": p8_echo_summary,
    }
    report_path = evidence_dir / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote report to {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

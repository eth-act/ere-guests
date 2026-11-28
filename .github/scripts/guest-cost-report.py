#!/usr/bin/env python3

"""Render the estimated cost difference between the base and head guest ELFs as Markdown."""

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path

WARN_PERCENT = 1.0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--matrix", type=json.loads, required=True)
    return parser.parse_args()


def read_report(reports: Path, stateless_validator: str, zkvm: str, side: str) -> dict | None:
    path = reports / f"{stateless_validator}-{zkvm}-{side}.json"
    return json.loads(path.read_text()) if path.is_file() else None


def blocks(report: dict | None, field: str) -> dict[str, dict]:
    """Return the blocks of `report` that carry `field`, keyed by name."""
    return {b["name"]: b for b in report["blocks"] if field in b} if report else {}


def costs(estimated: dict[str, dict], names: set[str]) -> dict[str, int]:
    """Return the cost per component summed over the blocks in `names`."""
    totals: dict[str, int] = {}
    for name in names:
        for component, value in estimated[name]["cost"].items():
            totals[component] = totals.get(component, 0) + value
    return totals


def peak_heap(estimated: dict[str, dict]) -> int | None:
    peaks = [b["peak_heap_bytes"] for b in estimated.values() if b["peak_heap_bytes"] is not None]
    return max(peaks, default=None)


def number(value: int | None) -> str:
    return "-" if value is None else f"{value:,}"


def billions(value: float | None) -> str:
    return "-" if value is None else f"{value / 1e9:,.2f}"


def mebibytes(value: int | None) -> str:
    return "-" if value is None else f"{value / 2**20:,.1f}"


def delta(base: float | None, head: float | None) -> float | None:
    """Return the change from `base` to `head` in percent."""
    if not base or head is None:
        return None
    return (head - base) / base * 100


def change(base: float | None, head: float | None) -> str:
    percent = delta(base, head)
    if percent is None:
        return "-"
    mark = ""
    if percent > WARN_PERCENT:
        mark = " :warning:"
    elif percent < -WARN_PERCENT:
        mark = " :arrow_down:"
    # A change that rounds to zero prints without a sign, so a tiny decrease isn't `-0.00%`.
    rounded = f"{percent:+.2f}"
    return f"{rounded.lstrip('+-') if float(rounded) == 0 else rounded}%{mark}"


def comparison(base: float | None, head: float | None, unit: Callable, status: str | None = None) -> str:
    """Return `base → head (change)`, with `status` in place of the change when given."""
    note = status or change(base, head)
    return f"{unit(base)} → {unit(head)}" + (f" ({note})" if note != "-" else "")


def render_pair(
    stateless_validator: str,
    zkvm: str,
    sides: set[str],
    base: dict | None,
    head: dict | None,
) -> tuple[str, list[str], list[str] | None]:
    """Return the overview row, the detail lines and what moved past the warning threshold.

    The last item is None when the pair could not be compared.
    """
    base_estimated, head_estimated = blocks(base, "cost"), blocks(head, "cost")
    names = set(head_estimated) & set(base_estimated) if base else set(head_estimated)
    base_costs = costs(base_estimated, names) if base else {}
    head_costs = costs(head_estimated, names)
    base_total = sum(base_costs.values()) if base and names else None
    head_total = sum(head_costs.values()) if head and names else None
    reports = {"base": base, "head": head}
    failed = {side: blocks(report, "error") for side, report in reports.items()}

    if head is None:
        status = "no head report"
    elif "base" not in sides:
        status = "new guest"
    elif base is None:
        status = "no base report"
    elif not names:
        status = "no block estimated on both"
    else:
        status = change(base_total, head_total)
    if any(failed.values()):
        status += f", :warning: {sum(len(f) for f in failed.values())} failed"

    base_per_block = base_total / len(names) if base_total is not None else None
    head_per_block = head_total / len(names) if head_total is not None else None
    base_heap, head_heap = peak_heap(base_estimated), peak_heap(head_estimated)
    row = (
        f"| {stateless_validator} on {zkvm} "
        f"| {comparison(base_per_block, head_per_block, billions, status)} "
        f"| {comparison(base_heap, head_heap, mebibytes)} |"
    )
    moved = None
    if base and head and names:
        moved = []
        for label, base_value, head_value in [
            ("cost", base_per_block, head_per_block),
            ("peak heap", base_heap, head_heap),
        ]:
            percent = delta(base_value, head_value)
            if percent is not None and abs(percent) > WARN_PERCENT:
                moved.append(f"{label} {percent:+.2f}%")
    details = []
    if base and head and names:
        details += [
            f"Cost summed over the {len(names)} blocks compared.",
            "",
            "| Component | Base | Head | Change |",
            "| --- | ---: | ---: | ---: |",
            *(
                f"| `{component}` | {number(base_costs.get(component))} "
                f"| {number(head_costs.get(component))} "
                f"| {change(base_costs.get(component), head_costs.get(component))} |"
                for component in sorted(set(base_costs) | set(head_costs))
            ),
            f"| **total** | **{number(base_total)}** | **{number(head_total)}** "
            f"| **{change(base_total, head_total)}** |",
            "",
        ]
    if base or head:
        details += [
            " ".join(
                f"{side.capitalize()} ELF `{report['elf_sha256'][:12]}` "
                f"targets `{report['zkvm_version']}`."
                for side, report in reports.items()
                if report
            ),
            "",
        ]
    for side, failures in failed.items():
        if failures:
            details += [
                f"Blocks that failed on the {side} ELF:",
                *(f"- `{name}`: {block['error']}" for name, block in failures.items()),
                "",
            ]
    if details:
        summary = f"<details><summary>{stateless_validator} on {zkvm}</summary>"
        details = [summary, "", *details, "</details>", ""]
    return row, details, moved


def render(reports: Path, matrix: dict) -> str:
    """Build the whole comment body."""
    sides: dict[tuple[str, str], set[str]] = {}
    for entry in matrix["include"]:
        sides.setdefault((entry["stateless_validator"], entry["zkvm"]), set()).add(entry["side"])

    rows, details, moved, measured = [], [], [], None
    compared = False
    for (stateless_validator, zkvm), pair_sides in sorted(sides.items()):
        base = read_report(reports, stateless_validator, zkvm, "base")
        head = read_report(reports, stateless_validator, zkvm, "head")
        measured = measured or head or base
        row, pair_details, pair_moved = render_pair(stateless_validator, zkvm, pair_sides, base, head)
        rows.append(row)
        details += pair_details
        if pair_moved is not None:
            compared = True
        if pair_moved:
            moved.append(f"{stateless_validator} on {zkvm} ({', '.join(pair_moved)})")

    lines = ["### Estimated guest cost", ""]
    if measured:
        lines += [
            f"Measured over {len(measured['blocks'])} `{measured['fixture_set']}` blocks "
            f"ending at {measured['fixture_end_block']:,}.",
            "",
        ]
    if moved:
        lines += [f"Moved by more than {WARN_PERCENT:g}%: {', '.join(moved)}.", ""]
    elif compared:
        lines += [f"No guest moved by more than {WARN_PERCENT:g}%.", ""]
    return "\n".join(
        [
            *lines,
            "| Guest | Cost per block (billions) | Peak heap (MiB) |",
            "| --- | ---: | ---: |",
            *rows,
            "",
            *details,
        ]
    )


def main() -> None:
    args = parse_args()
    print(render(args.reports, args.matrix))


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, RuntimeError, ValueError) as error:
        sys.exit(str(error))

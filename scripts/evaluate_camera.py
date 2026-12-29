"""Local-only smoke evaluation against labeled JPEGs. Reports aggregate counts."""
import argparse
import base64
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from face import extract_face


def evaluate(folder, extract=extract_face):
    summary = {}
    for label in ("live", "spoof"):
        files = [p for p in (folder / label).iterdir() if p.suffix.lower() in {".jpg", ".jpeg"}]
        if not files:
            raise ValueError("Provide both live/ and spoof/ JPEG samples")
        counts = dict(accepted=0, rejected=0, errors=0)
        for path in files:
            try:
                frame = "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode()
                extract(frame)
            except ValueError as error:
                if str(error) == "Expected one live face":
                    counts["rejected"] += 1
                else:
                    counts["errors"] += 1
            except Exception:
                counts["errors"] += 1
            else:
                counts["accepted"] += 1
        summary[label] = counts
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    folder = parser.parse_args().folder.resolve()
    if folder.is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("Keep private evaluation images outside the repository.")
    report = evaluate(folder)
    print(report)
    if any(row["errors"] for row in report.values()):
        sys.exit("Incomplete evaluation. Check model availability and input quality.")
    if report["spoof"]["accepted"] or report["live"]["rejected"]:
        sys.exit("Mismatched samples. Review before using the model.")

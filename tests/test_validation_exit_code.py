from pathlib import Path

from cwltool.main import main


def test_validation_error_exit_code_34(tmp_path: Path) -> None:
    bad_cwl = tmp_path / "bad.cwl"
    bad_cwl.write_text("cwlVersion: v1.2\nclass: InvalidClass\n", encoding="utf-8")
    assert main(["--validate", str(bad_cwl)]) == 34

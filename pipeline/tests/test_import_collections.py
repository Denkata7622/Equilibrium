"""Unit tests for pipeline/import_collections.py — stdlib only, no API."""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import import_collections as ic  # noqa: E402


class TestSegmentation(unittest.TestCase):
    def test_explicit_markers_bulgarian(self):
        text = (
            "Тема 1. Неравенства\n\n"
            "Задача 1. Докажете, че $a^2+b^2 \\ge 2ab$ за всички реални $a,b$.\n"
            "Решение. Следва от $(a-b)^2 \\ge 0$.\n\n"
            "Задача 2. Намерете максимума на $x(1-x)$ за $x \\in [0,1]$.\n"
        )
        meta = {"grade": None, "year": 2024, "round": "collection", "source": "test"}
        got = ic.segment_text(text, meta, "test.txt")
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0]["num"], "1")
        self.assertIn("a^2+b^2", got[0]["statement"])
        self.assertIn("(a-b)^2", got[0]["solution"])
        self.assertEqual(got[0]["section"], "Тема 1. Неравенства")
        self.assertEqual(got[1]["topic"], "inequalities")

    def test_bare_numbered_requires_two(self):
        text = "1. Първа задача с достатъчно дълъг текст, за да мине филтъра.\n\n2. Втора задача също с достатъчно дълъг текст за филтъра.\n"
        meta = {"grade": 9, "year": None, "round": "collection", "source": "test"}
        got = ic.segment_text(text, meta, "test.txt")
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0]["grade"], 9)
        self.assertEqual(ic.segment_text("1. Само един ред без втори маркер.", meta, "x"), [])

    def test_solution_marker_and_answer(self):
        a = ic.split_solution("Задача. Намерете $x$. Решение. $x=1$.")
        self.assertEqual(a["statement"], "Задача. Намерете $x$.")
        self.assertEqual(a["solution"], "$x=1$.")
        b = ic.split_solution("Намерете $x$, ако $x+1=2$.\nОтговор: $x=1$.")
        self.assertEqual(b["answer"], "$x=1$.")
        self.assertEqual(b["solution"], "")

    def test_topic_classification(self):
        self.assertEqual(ic.classify_topic("Даден е триъгълник ABC с окръжност."), "geometry")
        self.assertEqual(ic.classify_topic("Намерете всички прости числа, които делят 2024."), "number_theory")
        self.assertEqual(ic.classify_topic("Колко начина има да оцветим граф с 3 цвята?"), "combinatorics")
        self.assertEqual(ic.classify_topic("Докажете неравенството чрез AM-GM."), "inequalities")

    def test_clean_text_and_metadata(self):
        self.assertEqual(ic.clean_page_text("триъг-\nълник  \n\n\nABC"), "триъгълник\n\nABC")
        meta = ic.infer_meta(Path("OLI-2-Областен кръг-2025-11 кл-probs.pdf"))
        self.assertEqual(meta["round"], "oblasten")
        self.assertEqual(meta["year"], 2025)
        self.assertEqual(meta["grade"], 11)
        meta2 = ic.infer_meta(Path("BMC_2003-2006.pdf"))
        self.assertEqual(meta2["round"], "bmc")


class TestDedupe(unittest.TestCase):
    def test_exact_and_similar(self):
        d = ic.Deduper()
        d.add("a", "Да се намери всички естествени числа n, за които n^2 + 1 се дели на n + 1.")
        self.assertEqual(d.find("Да се намери всички естествени числа n, за които n^2 + 1 се дели на n + 1."), "a")
        self.assertEqual(d.find("Да се намерят всички естествени числа n, за които n^2+1 се дели на n+1."), "a")
        self.assertIsNone(d.find("Да се докаже, че триъгълник ABC е равнобедрен."))


class TestOCRAndScan(unittest.TestCase):
    def _workdir(self):
        # Детерминирана папка в работното дърво. Windows sandbox-ът тук може да
        # блокира tempfile директории, затова не използваме TemporaryDirectory.
        p = Path(__file__).resolve().parent / "_work" / self.id().split(".")[-1]
        p.mkdir(parents=True, exist_ok=True)
        return p

    def test_ocr_cache_json(self):
        td = self._workdir()
        p = td / "Sample__v2.json"
        p.write_text(json.dumps([
            {"page": 1, "text": "Задача 1. Първа задача с достатъчно дълъг текст за теста."},
            {"page": 2, "text": "Задача 2. Втора задача с достатъчно дълъг текст за теста."},
        ], ensure_ascii=False), encoding="utf-8")
        pages = ic.read_ocr_cache(p)
        self.assertEqual(len(pages), 2)
        self.assertIn("Първа задача", pages[0])

    def test_scan_text_file(self):
        td = self._workdir()
        src = td / "сборник.txt"
        src.write_text(
            "Задача 1. Даден е триъгълник ABC с височина CH. Докажете, че AB = 2CH.\n"
            "Решение. Използваме свойство на правоъгълен триъгълник.\n\n"
            "Задача 2. Намерете всички прости числа p, за които p + 2 е просто.\n",
            encoding="utf-8",
        )
        out = td / "out"
        with redirect_stdout(io.StringIO()):
            stats = ic.scan([str(src)], out, min_confidence=0.62, apply=False)
        self.assertEqual(stats["candidates"], 2)
        self.assertTrue((out / "candidates.jsonl").exists())
        self.assertTrue((out / "review.md").exists())
        rows = [json.loads(line) for line in (out / "candidates.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual({r["topic"] for r in rows}, {"geometry", "number_theory"})

    def test_apply_only_ready(self):
        from unittest.mock import patch
        td = self._workdir()
        target = td / "classified.json"
        target.unlink(missing_ok=True)
        candidates = [
            {"id": "a", "statement": "Готова задача за банката с достатъчно дълъг текст.",
             "status": "ok", "confidence": 0.9, "source": "test", "page": 1, "num": "1",
             "round": "collection", "topic": "geometry"},
            {"id": "b", "statement": "Задача за преглед, която не бива да влиза автоматично.",
             "status": "needs_review", "confidence": 0.5, "source": "test", "page": 2, "num": "2",
             "round": "collection", "topic": "algebra"},
        ]
        with patch.object(ic, "COLLECTIONS_CLASSIFIED", target):
            res = ic.apply_candidates(candidates, 0.62)
        self.assertEqual(res["count"], 1)
        data = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(len(data["problems"]), 1)
        self.assertTrue(data["problems"][0]["collection"])


if __name__ == "__main__":
    unittest.main()

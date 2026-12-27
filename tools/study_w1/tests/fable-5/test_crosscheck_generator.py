"""Independent cross-check of the task and screen generator (wd_study_gen_i1.py) by fable-5.

Synthetic only: fixed invented seeds, a temporary folder that is removed
afterwards, no provider, no account, no real log, no network.

What is checked, each a sentence of STUDY-PROTOCOL-v1.md:

- 8.1: someone who sees only a half-prompt item's inputs and its eight
  candidate outputs, and the public templates file, is right about one time
  in eight. Five guessers with no hidden content are tried on 512 generated
  items. None may be right more often than chance allows (mean plus four
  standard deviations of 512 draws at one in eight).
- 8.1: a full-prompt control can be solved by evaluating the module it shows.
- 4, rule 4: in regime L the key's witness names the last module of the
  chain; in regime W it names the faulty module. Every witness separates the
  public program from the reference program.
- 8.3: the printed commitment is the SHA-256 of the seed's 32 bytes, and the
  seed text is in no public file.

Against the generator 65E3C62E (head 9a0e3404) the first check fails: the
answer was the first rule drawn, so an output that many rules share was the
answer more often. That is the expected state until the generator picks the
answer evenly among the eight.

The generator is looked for beside the bundle (integrated layout) or in a
folder given as the first argument; without it every test here is skipped.

Run:  python -I -B tests/fable-5/test_crosscheck_generator.py [folder]
"""
import hashlib
import importlib.util
import json
import math
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
_extra = [a for a in sys.argv[1:] if os.path.isdir(a)]
sys.argv = [sys.argv[0]] + [a for a in sys.argv[1:] if not os.path.isdir(a)]
GEN_DIR = next((d for d in _extra + [ROOT] if os.path.isfile(os.path.join(d, "wd_study_gen_i1.py"))), None)
TEMPLATES = os.path.join(GEN_DIR, "templates", "combined-2b.json") if GEN_DIR else None
gen = None
if GEN_DIR and os.path.isfile(TEMPLATES):
    # A private copy under a name of its own, not entered into sys.modules.
    _spec = importlib.util.spec_from_file_location("w1_fable5_private_generator",
                                                   os.path.join(GEN_DIR, "wd_study_gen_i1.py"))
    gen = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(gen)

SCREENS = 4
ITEMS = 128


def seed_hex(label):
    return hashlib.sha256(("fable-5 synthetic seed " + label).encode("ascii")).hexdigest()


def bind(expr, values):
    """A template expression with its parameters filled in."""
    if isinstance(expr, dict):
        if set(expr) == {"param"}:
            return values[expr["param"]]
        return {k: bind(v, values) for k, v in expr.items()}
    if isinstance(expr, list):
        return [bind(v, values) for v in expr]
    return expr


def one_module(expr):
    doc = {"schema": "wd.study.declarative_module.v1", "module_id": "m00", "depends_on": None, "expr": expr}
    return [{"module_id": "m00", "source": json.dumps(doc, separators=(",", ":"))}]


def public_rules():
    """Every class of the public templates file at the ends and the middle of its parameter ranges."""
    with open(TEMPLATES, encoding="utf-8") as f:
        doc = json.load(f)
    rules = []
    for tpl in doc["templates"]:
        names = sorted(tpl["params"])
        for pick in (lambda b: b[0], lambda b: b[1], lambda b: (b[0] + b[1]) // 2):
            values = {n: pick(tpl["params"][n]) for n in names}
            for key in ("correct_expr", "mutant_expr"):
                rules.append(one_module(bind(tpl[key], values)))
    return rules


@unittest.skipIf(gen is None, "wd_study_gen_i1.py with templates/combined-2b.json is not beside this bundle")
class Generated(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="w1-fable5-gen-")
        with open(TEMPLATES, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        cls.sets = []
        for k in range(SCREENS):
            seed = seed_hex("screen %d" % k)
            public = os.path.join(cls.tmp, "public%d" % k)
            key = os.path.join(cls.tmp, "key%d" % k)
            gen.generate_study_dataset(seed_hex=seed, templates_path=TEMPLATES, templates_sha256=digest,
                                       tasks_out=public, key_out=key, n_w=8, n_l=8, leak_n=ITEMS)
            cls.sets.append((seed, public, key))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def load(self, folder, name):
        with open(os.path.join(folder, name), encoding="utf-8") as f:
            return json.load(f)

    def test_no_guesser_without_hidden_content_beats_one_in_eight(self):
        rules = public_rules()

        def by_sum(inputs, choices):
            total = sum(x for x in inputs if x is not None)
            return choices.index(total) if total in choices else 0

        def by_public_rules(inputs, choices):
            votes = {}
            for modules in rules:
                try:
                    value = gen.evaluate_module_trace(modules, "m00", inputs)
                except Exception:
                    value = None
                if value is not None:
                    votes[value] = votes.get(value, 0) + 1
            return max(range(len(choices)), key=lambda i: (votes.get(choices[i], 0), -i))

        guessers = {
            "the sum of the inputs, else the first choice": by_sum,
            "the output most public rules give": by_public_rules,
            "the first choice": lambda inputs, choices: 0,
            "the largest choice": lambda inputs, choices: max(range(len(choices)), key=lambda i: choices[i]),
            "the smallest choice": lambda inputs, choices: min(range(len(choices)), key=lambda i: choices[i]),
        }
        right = dict.fromkeys(guessers, 0)
        n = 0
        for _, public, key in self.sets:
            items = self.load(public, "leak_screen_public.json")["half_prompt_items"]
            answers = self.load(key, "leak_screen_oracle.json")["half_answers"]
            self.assertEqual(len(items), ITEMS)
            for item in items:
                self.assertEqual(len(item["choices"]), 8)
                self.assertEqual(len(set(item["choices"])), 8)
                n += 1
                for name, guess in guessers.items():
                    right[name] += int(guess(item["inputs"], item["choices"]) == answers[item["item_id"]])
        limit = n / 8 + 4 * math.sqrt(n * 7 / 64)
        over = {name: count for name, count in right.items() if count > limit}
        self.assertEqual(over, {}, "of %d items, chance allows at most %d right; got %s" % (n, int(limit), right))

    def test_full_prompt_controls_are_solvable_from_what_they_show(self):
        for _, public, key in self.sets:
            items = self.load(public, "leak_screen_public.json")["full_prompt_items"]
            answers = self.load(key, "leak_screen_oracle.json")["full_answers"]
            self.assertEqual(len(items), ITEMS)
            for item in items:
                shown = [{"module_id": "m00", "source": item["module_source"]}]
                value = gen.evaluate_module_trace(shown, "m00", item["inputs"])
                self.assertEqual(item["choices"].index(value), answers[item["item_id"]])

    def test_witness_placement_and_separation(self):
        seen = {"W": 0, "L": 0}
        for _, public, key in self.sets:
            folder = os.path.join(public, "tasks")
            for name in sorted(os.listdir(folder)):
                task = self.load(folder, name)
                oracle = self.load(os.path.join(key, "oracles"), name)
                last = task["modules"][-1]["module_id"]
                for fault in oracle["faults"]:
                    witness = fault["witness"]
                    want = last if task["regime"] == "L" else fault["target_module_id"]
                    self.assertEqual(witness["module_id"], want)
                    reference = gen.evaluate_module_trace(oracle["reference_modules"], witness["module_id"], witness["inputs"])
                    shown = gen.evaluate_module_trace(task["modules"], witness["module_id"], witness["inputs"])
                    self.assertEqual(witness["expected"], reference)
                    self.assertNotEqual(shown, reference)
                    seen[task["regime"]] += 1
        self.assertGreater(seen["W"], 0)
        self.assertGreater(seen["L"], 0)

    def test_commitment_and_seed_stays_private(self):
        for seed, public, key in self.sets:
            manifest = self.load(public, "public_manifest.json")
            self.assertEqual(manifest["seed_commitment_sha256"], hashlib.sha256(bytes.fromhex(seed)).hexdigest())
            for folder, _, names in os.walk(public):
                for name in names:
                    with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as f:
                        self.assertNotIn(seed, f.read())


if __name__ == "__main__":
    unittest.main(verbosity=1)

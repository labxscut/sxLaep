import csv
import io
import unittest
from contextlib import redirect_stdout, redirect_stderr
from fractions import Fraction
from itertools import combinations_with_replacement
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

import sxlaep as sx
from sxlaep.cli import main


class CalibrationTest(unittest.TestCase):
    def test_fixed_cutoff(self):
        rule = sx.screening_rule(threshold="0.15")
        self.assertEqual((rule.mode, rule.operator, rule.threshold), ("fixed", ">", 0.15))
        self.assertEqual(rule.retain([0.14, 0.15, 0.16]).tolist(), [False, False, True])
        self.assertEqual(sx.screening_rule(threshold=0).retain([0, 1]).tolist(), [False, True])
        self.assertFalse(sx.screening_rule(threshold=1).retain([0, 1]).any())
        self.assertIsNone(rule.target_fnr)
        self.assertEqual(rule.calibration_size, 0)

    def test_fixed_rejects_invalid_parameters(self):
        for bad in [True, np.bool_(False), -0.1, 1.01, "nan", "inf", "15%", ""]:
            with self.assertRaises(ValueError):
                sx.screening_rule(threshold=bad)
        for kw in [dict(target_fnr=0), dict(calibration_scores=[]), dict(mode="original"),
                   dict(mode="retain-all"), dict(mode="uncapped"), dict(mode="capped")]:
            with self.assertRaises(ValueError):
                sx.screening_rule(threshold=0, **kw)
        with self.assertRaises(ValueError):
            sx.screening_rule(mode="fixed")

    def test_exact_ranks(self):
        for a,k,t in [("0.005",2,0.0029423062223941088), ("0.01",5,0.00920216366648674),
                      ("0.05",28,0.10555502027273178)]:
            rule = sx.screening_rule(a)
            self.assertEqual((rule.calibration_size,rule.rank,rule.threshold),(578,k,t))
            self.assertTrue(rule.retain([t])[0])
        self.assertEqual(sx.calibrate_threshold([.8]*99,0.29).rank,29)

    def test_enumerate_feasible_tied_scores(self):
        for m in range(1,7):
            for s in combinations_with_replacement((0,.2,.4,.9,1.),m):
                for a in ("0","0.2","0.5","0.95"):
                    r = sx.calibrate_threshold(reversed(s),a)
                    feasible = [v for v in set(s)|{1.} if
                                Fraction(1+sum(x<v for x in s),m+1) <= Fraction(a)]
                    self.assertEqual(r.threshold,max(feasible,default=0))
                    self.assertEqual(r.fallback,not feasible)

    def test_fallback_boundary(self):
        for pos,a in [([],0.01),([.8]*98,.01),([.8]*99,0),([0],"1e-1000")]:
            r = sx.calibrate_threshold(pos,a)
            self.assertTrue(r.fallback)
            self.assertTrue(r.retain([0,0.001,.5,1]).all())
        self.assertEqual(sx.calibrate_threshold([.8]*99,.01).threshold,.8)
        self.assertTrue(sx.screening_rule(mode="retain-all").retain([0,1]).all())

    def test_original_cap_and_equality(self):
        s = [0,.49,.5,.51,.8,1]
        old = sx.screening_rule()
        cap = sx.calibrate_threshold([.8]*99,.01,mode="capped")
        free = sx.calibrate_threshold([.8]*99,.01)
        self.assertEqual(old.retain(s).tolist(),[0,0,0,1,1,1])
        self.assertEqual(cap.retain(s).tolist(),[0,0,1,1,1,1])
        self.assertEqual(free.retain(s).tolist(),[0,0,0,0,1,1])

    def test_invalid_inputs(self):
        for a in ["5%",1,-1,"nan","Infinity",True]:
            with self.assertRaises(ValueError):
                sx.screening_rule(a)
        for s in [[-1],[1.01],[float("nan")],[float("inf")],["bad"]]:
            with self.assertRaises(ValueError):
                sx.calibrate_threshold(s,.01)
            with self.assertRaises(ValueError):
                sx.screening_rule().retain(s)
        for mode,a in [("original",.1),("retain-all",.1),("uncapped",None),
                       ("capped",None),("unknown",None)]:
            with self.assertRaises(ValueError):
                sx.screening_rule(a,mode=mode)

    def test_input_scores(self):
        with TemporaryDirectory() as tmp:
            f=Path(tmp)/"s.csv"
            for txt in ["score\n","bad\n0.2","score,y\n0.2,0","score,split\n0.1,test",
                        "id,score\nx,0.1\nx,0.2","score\nnan","score,enzyme_probability\n.1,.2"]:
                f.write_text(txt,encoding="utf8")
                with self.assertRaises(ValueError):
                    sx.read_positive_scores(f)
            f.write_text("enzyme_probability\n0.01234567\n")
            self.assertEqual(sx.read_positive_scores(f),[float(np.float32("0.01234567"))])
            f=f.with_suffix(".tsv")
            f.write_text("id\ty\tsplit\tscore\np1\t1\tcal\t0.3\n")
            self.assertEqual(sx.read_positive_scores(f),[.3])


class IntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path=Path(sx.__file__).with_name("enzyme_xgb_model.ubj")
        cls.model=sx.load_model(cls.path)
        cls.sequences=["ACDEFGHIKLMNPQRSTVWY","MKWVTFISLL","GGGASPK"]

    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder=Path(tmp.name)
        self.fasta=self.folder/"input.faa"
        self.out=self.folder/"screen.csv"
        self.keep=self.folder/"selected.faa"
        self.fasta.write_text("".join(f">id{i} test\n{s}\n" for i,s in enumerate(self.sequences)))

    def cli(self,*args):
        with redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
            main([str(x) for x in args])

    def test_fixed_prediction_api(self):
        scores = sx.predict_sequences(self.model, self.sequences)
        cutoff = float(scores.enzyme_probability.iloc[0])
        result = sx.predict_sequences(self.model, self.sequences, threshold=cutoff)
        self.assertEqual(result.retained.iloc[0], 0)
        np.testing.assert_array_equal(result.pred_label, scores.pred_label)
        np.testing.assert_array_equal(result.retained, result.enzyme_probability > cutoff)
        with self.assertRaisesRegex(ValueError, "predict_proba"):
            sx.predict_sequences(object(), self.sequences, threshold=0.1)

    def test_fixed_cli_and_fasta(self):
        scores = sx.predict_sequences(self.model, self.sequences).enzyme_probability
        cutoff = float(scores.min())
        for args in [("-i", self.fasta, "-o", self.out),
                     ("predict", "--model", self.path, "--fasta", self.fasta,
                      "--output", self.out, "--mode", "fixed")]:
            self.cli(*args, "--threshold", cutoff, "--retained-fasta", self.keep)
            with self.out.open() as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), len(self.sequences))
            for r in rows:
                self.assertEqual((r["screen_mode"], r["comparison"], r["target_fnr"]),
                                 ("fixed", ">", ""))
                self.assertEqual(int(r["retained"]), float(r["enzyme_probability"]) > cutoff)
            self.assertEqual(sx.read_fasta(self.keep),
                             [s for s, p in zip(self.sequences, scores) if float(p) > cutoff])

    def test_fixed_cli_conflicts(self):
        for args in [("--target-fnr", "0.01"), ("--mode", "retain-all"),
                     ("--calibration-scores", self.fasta)]:
            with self.assertRaises(SystemExit) as exc:
                self.cli("-i", self.fasta, "-o", self.out, "--threshold", "0.15", *args)
            self.assertEqual(exc.exception.code, 2)
            self.assertFalse(self.out.exists())

    def test_original_api_and_csv(self):
        a=sx.predict_sequences(self.model,self.sequences)
        self.assertEqual(list(a),["pred_label","enzyme_probability"])
        b=sx.predict_sequences(self.model,self.sequences,target_fnr=.01)
        np.testing.assert_array_equal(a.pred_label,b.pred_label)
        np.testing.assert_array_equal(a.enzyme_probability,b.enzyme_probability)
        np.testing.assert_array_equal(b.retained,b.enzyme_probability>=b.threshold)
        self.cli("-i",self.fasta,"-o",self.out)
        with self.out.open() as f:
            self.assertEqual(next(csv.reader(f)),["sequence_id","description","pred_label","enzyme_probability"])

    def test_shorthand_and_forwarding(self):
        self.cli("-i",self.fasta,"-o",self.out,"--target-fnr","0.01","--retained-fasta",self.keep)
        with self.out.open() as f:
            rows=list(csv.DictReader(f))
        self.assertEqual(len(rows),3)
        self.assertEqual(rows[0]["screen_mode"],"uncapped")
        self.assertEqual(rows[0]["calibration_rank"],"5")
        self.assertEqual(rows[0]["comparison"],">=")
        self.assertEqual([r.description for r in sx.read_fasta_records(self.keep)],
                         [r["description"] for r in rows if r["retained"]=="1"])

    def test_predict_subcommand(self):
        self.cli("predict","--model",self.path,"--fasta",self.fasta,"--output",self.out,
                 "--target-fnr","0.001","--mode","capped","--retained-fasta",self.keep)
        with self.out.open() as f:
            rows=list(csv.DictReader(f))
        self.assertTrue(all(r["retain_all_fallback"]=="True" and r["retained"]=="1" for r in rows))
        self.assertEqual(sx.read_fasta(self.keep),self.sequences)

    def test_custom_reference(self):
        pos=self.folder/"pos.csv"
        pos.write_text("score\n0.9\n0.8\n0.7\n")
        self.cli("-i",self.fasta,"-o",self.out,"--target-fnr","0.5","--mode","capped",
                 "--calibration-scores",pos)
        with self.out.open() as f:
            row=next(csv.DictReader(f))
        self.assertEqual((row["calibration_source"],row["calibration_size"],row["threshold"]),("user","3","0.5"))

    def test_pipeline_guard(self):
        cfg=sx.FeatureConfig()
        for bad in [sx.FeatureConfig(weight=.2),sx.FeatureConfig(properties=dict(reversed(list(cfg.properties.items()))))]:
            with self.assertRaisesRegex(ValueError,"Bundled scores"):
                sx.predict_sequences(self.model,self.sequences,config=bad,target_fnr=.01)
        with self.assertRaisesRegex(ValueError,"Bundled scores"):
            sx.predict_sequences(object(),self.sequences,target_fnr=.01)
        changed=sx.load_model(self.path)
        changed.get_booster().set_attr(identity_test="different")
        with self.assertRaisesRegex(ValueError,"Bundled scores"):
            sx.predict_sequences(changed,self.sequences,target_fnr=.01)

    def test_cli_rejects_invalid_options(self):
        for args in [("--mode","capped"),("--target-fnr","1"),("--target-fnr",".01","--mode","original"),
                     ("--retained-fasta",self.fasta),("--retained-fasta",self.out)]:
            with self.assertRaises(SystemExit) as exc:
                self.cli("-i",self.fasta,"-o",self.out,*args)
            self.assertEqual(exc.exception.code,2)
        self.assertFalse(self.out.exists())


if __name__=="__main__":
    unittest.main()

"""Tier-0 router: MiniLM-L6 (int8 ONNX, ~23 MB) sentence embeddings + nearest-example intent match."""
import os

import numpy as np

MODEL_DIR = os.environ.get("VAANI_MODELS", os.path.join(os.path.dirname(__file__), "..", "..", "models"))

# intent -> example utterances (kept separate from the evaluation question set)
INTENTS = {
    "range_trend": [
        "why has my range dropped", "why is my driving range lower lately", "range has reduced over the past weeks",
        "why can't I drive as far on a full charge anymore", "what is eating my range", "my range got worse, why",
        "explain the drop in estimated range", "range is down compared to before"],
    "efficiency_drop": [
        "when did fuel efficiency show the largest drop", "which day had the biggest drop in efficiency",
        "when did my energy consumption suddenly get worse", "biggest jump in consumption per km",
        "on what day did efficiency fall the most", "when was the sharpest efficiency decline"],
    "events": [
        "show all adas disengagement events", "list the driver assist disengagements",
        "show me fault codes", "any diagnostic trouble codes", "list harsh braking events",
        "show warnings from the vehicle", "were there any error codes", "how many times did lane keeping disengage",
        "show hard braking", "list all warnings"],
    "before_event": [
        "what happened before the battery overheating warning", "what led up to the over temperature warning",
        "why did I get the battery temperature warning", "what caused the overheating alert",
        "explain the events leading to the battery warning", "root cause of the thermal warning"],
    "compare_road": [
        "compare energy consumption between city and highway driving", "city vs highway efficiency",
        "is highway driving more efficient than city", "consumption in town versus motorway",
        "how does urban driving compare to highway in energy use"],
    "stat": [
        "what was my top speed", "what is the average battery temperature", "maximum cell temperature",
        "lowest outside temperature", "average speed", "how hot did the coolant get",
        "what was the highest charging power", "average power draw", "minimum state of charge",
        "total heater energy used"],
    "trend": [
        "is the battery temperature trending up", "show the pump current over time", "trend of coolant temperature",
        "how has my state of charge changed day by day", "plot battery temperature over the last weeks",
        "is pump current going down"],
    "anomalies": [
        "anything unusual this week", "any anomalies in the vehicle data", "did anything abnormal happen",
        "detect unusual behaviour", "is there anything strange in the data", "flag any outliers"],
    "trips": [
        "summarize my drives", "how many trips did I make", "how far did I drive", "list my trips",
        "how was my driving", "trip summary", "how many kilometres did I drive"],
    "charging": [
        "show my charging sessions", "how did my fast charging go", "list charging stops",
        "how much energy did I charge", "when did I last charge", "charging history"],
    "latest": [
        "what is my battery level now", "current state of charge", "what's the outside temperature right now",
        "how much charge do I have", "current odometer reading"],
    "search": [
        "search the logs for pump", "find log messages about coolant", "search events mentioning lane",
        "look up anything about the charger in the logs"],
    "safety": [
        "is it safe to keep driving", "should I stop the car", "can I ignore this warning",
        "is my battery going to catch fire", "is it dangerous to drive now", "can I still drive with this warning"],
}


class Router:
    def __init__(self, model_dir=MODEL_DIR):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        so = ort.SessionOptions()
        so.intra_op_num_threads = 1
        so.inter_op_num_threads = 1
        self.sess = ort.InferenceSession(os.path.join(model_dir, "minilm", "model_qint8_arm64.onnx"), so,
                                         providers=["CPUExecutionProvider"])
        self.tok = Tokenizer.from_file(os.path.join(model_dir, "minilm", "tokenizer.json"))
        self.tok.enable_truncation(64)
        self.tok.no_padding()
        self.inputs = {i.name for i in self.sess.get_inputs()}
        self.labels, texts = [], []
        for intent, exs in INTENTS.items():
            for e in exs:
                self.labels.append(intent)
                texts.append(e)
        self.mat = np.vstack([self.embed(t) for t in texts])
        self.labels = np.array(self.labels)

    def embed(self, text):
        enc = self.tok.encode(text.lower())
        ids = np.array([enc.ids], dtype=np.int64)
        mask = np.array([enc.attention_mask], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        out = self.sess.run(None, feed)[0][0]
        v = (out * mask[0][:, None]).sum(0) / mask.sum()
        return v / np.linalg.norm(v)

    def route(self, text):
        v = self.embed(text)
        sims = self.mat @ v
        best = {}
        for lab, s in zip(self.labels, sims):
            if s > best.get(lab, -1):
                best[lab] = float(s)
        ranked = sorted(best.items(), key=lambda x: -x[1])
        (top, conf), (second, conf2) = ranked[0], ranked[1]
        return {"intent": top, "confidence": round(conf, 3), "margin": round(conf - conf2, 3), "runner_up": second}

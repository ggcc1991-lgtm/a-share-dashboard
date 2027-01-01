"""把 echarts + data/latest.json + data/history.json 内联进 index.html（离线可用）。"""
import json
from pathlib import Path
ROOT = Path(__file__).resolve().parent

def _js(obj):
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")

def build():
    t = (ROOT / "template.html").read_text(encoding="utf-8")
    ech = (ROOT / "vendor/echarts.min.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
    latest = json.loads((ROOT / "data/latest.json").read_text(encoding="utf-8"))
    hp = ROOT / "data/history.json"
    hist = json.loads(hp.read_text(encoding="utf-8")) if hp.exists() else {}
    ep = ROOT / "data/extra_history.json"
    if ep.exists():
        hist.update(json.loads(ep.read_text(encoding="utf-8")))
    t = t.replace("/*__ECHARTS__*/", ech).replace("/*__LATEST__*/null", _js(latest)).replace("/*__HISTORY__*/null", _js(hist))
    (ROOT / "index.html").write_text(t, encoding="utf-8")
    print("已生成 index.html", len(t))

if __name__ == "__main__":
    build()

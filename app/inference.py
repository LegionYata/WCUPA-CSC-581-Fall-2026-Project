"""inference: fetches the preprocessing metadata and the raw image from storage, runs
MobileNet-SSD object detection (Caffe model via OpenCV DNN), stores the result JSON.
Every request is appended to /var/log/app/access.log, which the access-logger sidecar streams.
"""

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import POD, UUID_RE, http, log, quiet_health_logs, read_body, send  # noqa: E402

PORT = int(os.environ.get("PORT", "8082"))
STORAGE = os.environ.get("STORAGE_URL", "http://storage-svc:8083")
ACCESS_LOG = os.environ.get("ACCESS_LOG", "/var/log/app/access.log")
THRESHOLD = float(os.environ.get("CONFIDENCE_THRESHOLD", "0.5"))
PROTOTXT = os.environ.get("MODEL_PROTOTXT", "/models/deploy.prototxt")
WEIGHTS = os.environ.get("MODEL_WEIGHTS", "/models/mobilenet_iter_73000.caffemodel")
CV_THREADS = int(os.environ.get("CV_THREADS", "1"))
MODEL_NAME = "MobileNet-SSD (Caffe, PASCAL VOC 20 classes) via OpenCV DNN"
# Class index -> label, as trained in chuanqi305/MobileNet-SSD (0 = background).
CLASSES = ["background", "aeroplane", "bicycle", "bird", "boat", "bottle", "bus", "car", "cat",
           "chair", "cow", "diningtable", "dog", "horse", "motorbike", "person", "pottedplant",
           "sheep", "sofa", "train", "tvmonitor"]

MODEL = {"net": None, "error": None}
NET_LOCK = threading.Lock()  # cv2.dnn.Net is not safe for concurrent forward() calls


def load_model():
    """Load the network once; runs in a background thread so /healthz can report progress."""
    try:
        import cv2
        cv2.setNumThreads(CV_THREADS)
        start = time.time()
        net = cv2.dnn.readNetFromCaffe(PROTOTXT, WEIGHTS)
        net.setPreferableBackend(cv2.dnn.DNN_BACKEND_OPENCV)
        net.setPreferableTarget(cv2.dnn.DNN_TARGET_CPU)
        MODEL["net"] = net
        log(f"model loaded in {(time.time() - start) * 1000:.0f} ms: {MODEL_NAME} "
            f"(opencv {cv2.__version__}, weights {WEIGHTS})")
    except Exception as e:
        MODEL["error"] = repr(e)
        log(f"MODEL LOAD FAILED: {e!r} (prototxt={PROTOTXT}, weights={WEIGHTS})")


def detect(image_bytes, size=(300, 300), mean=127.5, scale=1 / 127.5, threshold=THRESHOLD):
    """Run MobileNet-SSD on encoded JPEG/PNG bytes.
    Returns detections with bboxes in original-image pixel coordinates, best first."""
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("could not decode image")
    h, w = img.shape[:2]
    blob = cv2.dnn.blobFromImage(cv2.resize(img, size), scale, size, mean)
    with NET_LOCK:
        MODEL["net"].setInput(blob)
        out = MODEL["net"].forward()  # shape (1, 1, N, 7): [_, class, conf, x1, y1, x2, y2] (0..1)
    detections = []
    for _, cls, conf, x1, y1, x2, y2 in out[0, 0]:
        if conf < threshold or not 0 < int(cls) < len(CLASSES):
            continue
        detections.append({
            "label": CLASSES[int(cls)],
            "confidence": round(float(conf), 4),
            "bbox": {"x_min": int(max(0.0, min(1.0, x1)) * w), "y_min": int(max(0.0, min(1.0, y1)) * h),
                     "x_max": int(max(0.0, min(1.0, x2)) * w), "y_max": int(max(0.0, min(1.0, y2)) * h)},
        })
    detections.sort(key=lambda d: d["confidence"], reverse=True)
    return detections


def access_log(image_id, status, latency_ms):
    line = (f"{time.strftime('%Y-%m-%dT%H:%M:%S')} pod={POD} method=POST path=/infer "
            f"id={image_id} status={status} latency_ms={latency_ms:.1f}\n")
    try:
        with open(ACCESS_LOG, "a") as fh:
            fh.write(line)
    except OSError as e:
        log(f"cannot write access log: {e}")


@quiet_health_logs
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/healthz":
            if MODEL["net"] is not None:
                return send(self, 200, "ok", "text/plain")
            if MODEL["error"]:
                return send(self, 500, f"model load failed: {MODEL['error']}", "text/plain")
            return send(self, 503, "model loading", "text/plain")
        send(self, 404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/infer":
            return send(self, 404, {"error": "not found"})
        start = time.time()
        image_id = ""
        try:
            image_id = json.loads(read_body(self) or b"{}").get("id", "")
            if not UUID_RE.match(image_id):
                access_log(image_id, 400, 0)
                return send(self, 400, {"error": "id must be a UUIDv4"})
            status, body = http("GET", f"{STORAGE}/objects/processed/{image_id}.json")
            if status != 200:
                access_log(image_id, 404, (time.time() - start) * 1000)
                return send(self, 404, {"error": "processed input not found"})
            tensor = json.loads(body)
            if MODEL["net"] is None:
                access_log(image_id, 503, (time.time() - start) * 1000)
                return send(self, 503, {"error": "model not loaded yet", "detail": MODEL["error"]})
            status, raw = http("GET", f"{STORAGE}/objects/raw/{image_id}")
            if status != 200:
                access_log(image_id, 404, (time.time() - start) * 1000)
                return send(self, 404, {"error": "raw image not found"})
            # Use the preprocessor's model-input spec (300x300, mean 127.5, scale 1/127.5).
            shape = tensor.get("target_shape") or [300, 300, 3]
            norm = tensor.get("normalization") or {}
            t0 = time.time()
            detections = detect(raw, (int(shape[1]), int(shape[0])),
                                float(norm.get("mean", 127.5)), float(norm.get("scale", 1 / 127.5)))
            model_ms = (time.time() - t0) * 1000
            latency = (time.time() - start) * 1000
            result = {
                "id": image_id,
                "status": "completed",
                "model": MODEL_NAME,
                "confidence_threshold": THRESHOLD,
                "detections": detections,
                "input": tensor.get("source"),
                "preprocessed_by": tensor.get("preprocessed_by"),
                "served_by": POD,
                "inference_latency_ms": round(latency, 1),
                "completed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            http("PUT", f"{STORAGE}/objects/results/{image_id}.json", json.dumps(result).encode())
            access_log(image_id, 200, latency)
            top = ", ".join(f"{d['label']}:{d['confidence']:.2f}" for d in detections[:5]) or "none"
            log(f"inference done for {image_id}: {len(detections)} detection(s) [{top}] "
                f"model {model_ms:.1f} ms, total {latency:.1f} ms")
            send(self, 200, result)
        except Exception as e:
            access_log(image_id, 500, (time.time() - start) * 1000)
            log(f"inference {image_id} failed: {e}")
            send(self, 500, {"error": str(e)})


if __name__ == "__main__":
    os.makedirs(os.path.dirname(ACCESS_LOG), exist_ok=True)
    threading.Thread(target=load_model, daemon=True).start()
    log(f"inference listening on :{PORT} (storage={STORAGE}, threshold={THRESHOLD})")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


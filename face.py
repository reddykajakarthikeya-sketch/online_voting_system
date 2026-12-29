"""Decode a bounded JPEG in memory. No raw image is persisted."""
import base64
from io import BytesIO

import numpy as np
from PIL import Image


def extract_face(data_url):
    header, _, payload = data_url.partition(",")
    if header != "data:image/jpeg;base64" or len(payload) > 1_500_000:
        raise ValueError("Expected a camera JPEG")
    with Image.open(BytesIO(base64.b64decode(payload, validate=True)), formats=["JPEG"]) as image:
        if image.width * image.height > 2_100_000:
            raise ValueError("Frame too large")
        frame = np.asarray(image.convert("RGB"))[:, :, ::-1].copy()

    from deepface import DeepFace

    faces = DeepFace.represent(img_path=frame, model_name="Facenet",
                               detector_backend="opencv", enforce_detection=True)
    if len(faces) != 1:
        raise ValueError("Expected exactly one face")
    return faces[0]["embedding"]

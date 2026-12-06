"""Conservative matching of cropped versions of one product photograph."""

from .image_local import _open


def _features(data):
    import cv2
    import numpy as np

    image = _open(data)
    image.thumbnail((384, 384))
    rgb = np.asarray(image.convert("RGB"))
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    detector = cv2.ORB_create(nfeatures=400, edgeThreshold=16, fastThreshold=10)
    points, descriptors = detector.detectAndCompute(gray, None)
    return rgb, np.asarray([p.pt for p in points], dtype=np.float32), descriptors


def _match(left, right):
    import cv2
    import numpy as np

    a, pa, da = left
    b, pb, db = right
    if da is None or db is None or min(len(pa), len(pb)) < 16:
        return False
    neighbors = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(da, db, k=2)
    matches = [m for m, n in neighbors if m.distance < .75 * n.distance]
    if len(matches) < 14:
        return False
    src = pa[[m.queryIdx for m in matches]]
    dst = pb[[m.trainIdx for m in matches]]
    transform, mask = cv2.estimateAffinePartial2D(src, dst, ransacReprojThreshold=2)
    if (transform is None or mask.sum() < max(12, .50 * len(matches))
            or not .68 <= transform[0, 0] <= 1.48 or abs(transform[0, 1]) > .035):
        return False
    # A recurring logo, pet's face or caption alone must not align two different views.
    points = src[mask.ravel() == 1]
    if (np.ptp(points, axis=0) < .30 * np.array(a.shape[1::-1])).any():
        return False
    h, w = b.shape[:2]
    overlap = cv2.warpAffine(np.full(a.shape[:2], 255, np.uint8), transform, (w, h)) == 255
    if overlap.mean() < .70:
        return False
    diff = cv2.absdiff(cv2.warpAffine(a, transform, (w, h)), b).max(axis=2)
    # Compare the central subject in color, allowing a replaced outer banner or frame.
    dy, dx = round(h * .15), round(w * .15)
    center = np.s_[dy:-dy, dx:-dx]
    values = diff[center][overlap[center]]
    if not values.size or values.mean() > 8 or (values > 50).mean() > .01:
        return False
    # A compact change near an edge may be a real product badge or fitting.
    _, _, boxes, _ = cv2.connectedComponentsWithStats(((diff > 65) & overlap).astype(np.uint8))
    for x, y, width, height, area in boxes[1:]:
        if (area > .002 * h * w and x > .04 * w and y > .04 * h
                and x + width < .96 * w and y + height < .96 * h):
            return False
    return True


def same_composition(left, right):
    """Both inputs are locally fetched bytes. A weak geometric match is inconclusive."""
    try:
        import cv2
    except ImportError as exc:
        raise ValueError("本地裁切比对需要 OpenCV。") from exc
    try:
        a = _features(left)
        if left == right:
            return True
        b = _features(right)
        # Nearest-neighbor matching is directional. Keep the verdict independent of source order.
        return _match(a, b) or _match(b, a)
    except cv2.error as exc:
        raise ValueError("无法比对两张图片的构图。") from exc

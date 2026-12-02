"""The rat pose model's skeleton: which keypoints are joined by a line.

One definition, three readers:

    clients/gui.py            draws it on the live stream
    server (recording start)  stores it with the analysis run, so a recording
                              carries the skeleton it was made with
    data_retrieval_api        the fallback for recordings made before it was
                              stored, and what the archive web UI draws

Edges are index pairs into `KEYPOINT_NAMES` (the model's output order), not
names, because that is how every consumer indexes the keypoint arrays.
"""

KEYPOINT_NAMES = ["nose", "l_eye", "r_eye", "neck", "back",
                  "tail", "f_l_paw", "f_r_paw"]

# rough rat skeleton over the 8 keypoints
SKELETON = [(0, 1), (0, 2), (1, 3), (2, 3), (3, 4), (4, 5), (3, 6), (3, 7)]


def edges_for(n_keypoints, edges=None):
    """The edges that are valid for a model with `n_keypoints` outputs.

    A recording from a different model (the yolo11n-pose person fallback has 17
    keypoints) must not be drawn with a rat skeleton whose indices happen to
    fall in range, so the default applies only when the count matches.
    """
    edges = SKELETON if edges is None else edges
    if edges is SKELETON and n_keypoints != len(KEYPOINT_NAMES):
        return []
    return [[int(a), int(b)] for a, b in edges
            if 0 <= int(a) < n_keypoints and 0 <= int(b) < n_keypoints]

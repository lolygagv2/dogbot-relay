"""Frame Feed v1 shared contract (F1, F6, F9, F10) and the labeling prompts. Names are exact: the robot
and the app are built against the same strings."""
from __future__ import annotations

LABEL_SET_VERSION = "ls-1"
PROMPT_VERSION = "ff-1"
KIND = "frame_sample"
# where local_label came from (2026-12-27): the coach pipeline, or a guess from that one frame's keypoints.
# None: the robot did not say (every frame before this date is pipeline or has no label).
LABEL_SOURCES = ("pipeline", "frame_guess")

REASONS = ("periodic", "close_call", "random", "cue", "treat", "bark", "tag", "import")
MODES = ("idle", "silent_guardian", "coach", "mission", "manual")

POSTURES = ("sit", "down", "on_side", "on_back", "stand", "moving", "play_bow", "jumping", "other", "cant_tell")
SIGNALS = ("tail_tucked", "tail_wagging", "ears_back", "crouched", "stiff", "hunched", "limping", "panting",
           "shaking", "lip_licking", "yawning", "teeth_showing", "hackles_up", "vomiting", "scratching",
           "licking_self", "eating", "drinking", "eyes_closed", "hiding", "pawing_at_robot", "mouth_open_barking")
OWNER_WORDS = ("happy", "calm", "sleepy", "playful", "excited", "curious", "begging", "scared", "upset", "angry",
               "sick", "hurt", "tired", "none")

# the robot sends exactly stand, sit, lie, spin (2026-12-26)
LOCAL_TO_POSTURE = {"sit": "sit", "sitting": "sit", "down": "down", "lie": "down", "lying": "down",
                    "stand": "stand", "standing": "stand", "spin": "moving"}

NOTE_MAX_CHARS = 120
ACTION_MAX_CHARS = 40
FF_TAG_TEXT_MAX_CHARS = 40
FF_TAG_REPLY_TIMEOUT_S = 10
FF_LABEL_MAX_REQUESTS_PER_RUN = 3000
FF_LABEL_BURST_MAX_FRAMES = 8
FF_RULER_SIZE = 400
FF_RELAY_MAX_GB = 20

_RULES_3_TO_8 = """3. posture, the dog's body position:
   sit = rear on the floor, front legs upright.
   down = lying upright with chest or belly on the floor, head up or resting.
   on_side = lying on its side.
   on_back = belly up.
   stand = on four legs, not moving.
   moving = walking or running.
   play_bow = front end low, rear end up.
   jumping = front paws or all paws off the floor.
   other = a clear position that is none of these.
   cant_tell = the picture does not show enough to decide.
   Small fluffy dogs look alike sitting and lying down. Decide from how high the chest is above the floor and whether the front legs are upright. If you still cannot tell, answer cant_tell. Never guess between sit and down.
4. signals: every item from the allowed list that you can see in the picture. Empty list if none.
5. owner_word: the one simple word an ordinary dog owner would use for how the dog seems in this picture. It is an everyday reading made by looking. It does not need certainty. Use none when nothing stands out or the dog cannot be seen well.
6. confidence: 0.0 to 1.0, how sure you are of posture and owner_word together.
7. note: at most 12 plain words about what is visible. Empty string if there is nothing to add.
8. If the text after the pictures says ir_mode: true, it is a night picture. Do not rely on color."""

SYSTEM_SINGLE = """You label one cropped camera picture taken by WIM-Z, a home robot that watches a dog. The crop was cut around what the robot's detector took to be a dog. Answer only with the JSON the schema asks for.

1. dog_visible: false if the crop shows no dog (a toy, a rope, a person, furniture). In that case posture is cant_tell, signals is empty and owner_word is none.
2. dog_count: how many dogs are visible in the crop. Label the dog nearest the centre.
""" + _RULES_3_TO_8

SYSTEM_BURST = """You label a short burst of cropped camera pictures taken by WIM-Z, a home robot that watches a dog. The pictures show the same dog in time order. Each picture comes after its label, Frame N. N counts pictures at 5 per second, so Frame 10 is 2 seconds after Frame 0. Answer only with the JSON the schema asks for.

1. frames: one entry for each picture you were given, with its N as burst_seq and the posture in that picture.
2. action: at most 5 plain words for what the dog did across the burst, for example "sat then lay down", "spun once", "rolled over", "stayed sitting". Answer "nothing clear" when you cannot tell.
   signals, owner_word, confidence, note and dog_visible describe the burst as a whole.
""" + _RULES_3_TO_8


def _enum(values: tuple) -> dict:
    return {"type": "string", "enum": list(values)}


def _object(props: dict) -> dict:
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_COMMON = {"signals": {"type": "array", "items": _enum(SIGNALS)}, "owner_word": _enum(OWNER_WORDS),
           "confidence": {"type": "number"}, "note": {"type": "string"}}
SCHEMA_SINGLE = _object({"dog_visible": {"type": "boolean"}, "dog_count": {"type": "integer"},
                         "posture": _enum(POSTURES), **_COMMON})
SCHEMA_BURST = _object({"dog_visible": {"type": "boolean"},
                        "frames": {"type": "array", "items": _object({"burst_seq": {"type": "integer"},
                                                                      "posture": _enum(POSTURES)})},
                        "action": {"type": "string"}, **_COMMON})

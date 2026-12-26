"""Frame Feed v1 (contract 1.0, 2026-12-26): dog crops from the robot, labeled nightly by Claude and
checked by Morgan. Everything is behind FRAME_FEED_ENABLED (default 0).

contract.py       names, lists and numbers from the shared contract
store.py          tables, intake, label rows, storage cap
label_job.py      python -m frame_feed.label_job   (the only code here that calls a model)
review.py         /frame-feed/review pages and scores
api.py            app endpoints and the status mirror
import_folder.py  python -m frame_feed.import_folder
export.py         python -m frame_feed.export
"""

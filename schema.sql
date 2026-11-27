-- Creates an empty podcast publication ledger. Run once in a fresh checkout.
BEGIN;
CREATE TABLE events (event_id INTEGER PRIMARY KEY, event_type TEXT, story_id TEXT, evidence TEXT, created_at TEXT, native_capture_id TEXT);
CREATE TABLE publications (story_id TEXT, edition_id TEXT, channel TEXT, account_ref TEXT, asset_sha256 TEXT, status TEXT, approval_ref TEXT, remote_url TEXT, updated_at TEXT, target_release_at TEXT, release_package_sha256 TEXT, native_episode_id TEXT, native_receipt_event_id INTEGER, UNIQUE(story_id,edition_id,channel,account_ref,asset_sha256));
CREATE TABLE voice_calls (call_id TEXT PRIMARY KEY, month TEXT NOT NULL, status TEXT NOT NULL, reserved_cny REAL NOT NULL, estimated_cny REAL, input_tokens INTEGER, output_tokens INTEGER, request_id TEXT, asset_sha256 TEXT, created_at TEXT NOT NULL, asr_receipt_sha256 TEXT, asr_equivalence_review_sha256 TEXT);
CREATE UNIQUE INDEX events_native_capture ON events(native_capture_id) WHERE native_capture_id IS NOT NULL;
CREATE UNIQUE INDEX publications_native_episode
                  ON publications(channel,account_ref,native_episode_id) WHERE native_episode_id IS NOT NULL;
CREATE UNIQUE INDEX publications_native_slot
                  ON publications(channel,account_ref,target_release_at) WHERE target_release_at IS NOT NULL;
COMMIT;

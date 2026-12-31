"""A made-up S3 bucket, as strict as the real one where a journal relies on it: versions, delete markers, conditional writes, lists in pages."""
import base64
import hashlib
import io
import threading
import time


class S3Error(Exception):
    """In the shape of botocore's ClientError."""

    def __init__(self, status, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class NoAnswer(Exception):
    """The connection broke, or it took too long."""


class MadeUpS3:
    def __init__(self, versioning=True, page=1000, slow=0.0):
        self.rows, self.versioning, self.page, self.slow, self.n = {}, versioning, page, slow, 0       # key -> [(version, body or None)], the newest first
        self.lock, self.calls, self.trouble, self.before = threading.Lock(), [], {}, None

    def _begin(self, what, kw):
        assert kw.pop("Bucket") == "made-up-bucket"
        if self.slow:
            time.sleep(self.slow)
        with self.lock:
            self.calls.append((what, kw.get("Key") or kw.get("Prefix")))
        if self.before:
            self.before(what, kw)
        return next(iter(self.trouble[what].pop(0) for _ in [0] if self.trouble.get(what)), None)         # what goes wrong with this request

    def put_object(self, **kw):
        wrong = self._begin("put", kw)
        assert kw["ChecksumAlgorithm"] == "SHA256" and set(kw) <= {"Key", "Body", "IfNoneMatch", "IfMatch", "ChecksumAlgorithm", "ContentType"}
        if isinstance(wrong, S3Error) or wrong == "lost before":
            raise wrong if isinstance(wrong, S3Error) else NoAnswer()
        with self.lock:
            rows = self.rows.setdefault(kw["Key"], [])
            now = rows[0][1] if rows else None                  # behind a delete marker the name counts as free, as in the real one
            if kw.get("IfNoneMatch") and now is not None:
                raise S3Error(412, "PreconditionFailed")
            if kw.get("IfMatch") and (now is None or kw["IfMatch"] != self.etag(now)):
                raise S3Error(412 if now else 404, "PreconditionFailed")
            self.n += 1
            version = f"v{self.n}" if self.versioning else "null"
            if not self.versioning:
                rows.clear()
            rows.insert(0, (version, bytes(kw["Body"])))
        if wrong == "lost after":
            raise NoAnswer()
        return {"ETag": self.etag(kw["Body"]), **({"VersionId": version} if self.versioning else {})}

    @staticmethod
    def etag(body):
        return '"' + base64.b16encode(hashlib.md5(body).digest()).decode().lower() + '"'

    def get_object(self, **kw):
        wrong = self._begin("get", kw)
        if wrong is not None:
            raise wrong if isinstance(wrong, S3Error) else NoAnswer()
        with self.lock:
            rows = self.rows.get(kw["Key"], [])
            row = next((r for r in rows if r[0] == kw["VersionId"]), None) if "VersionId" in kw else rows[0] if rows else None
        if row is None or row[1] is None:
            raise S3Error(404, "NoSuchKey")
        return {"Body": io.BytesIO(row[1]), "ETag": self.etag(row[1]), "VersionId": row[0]}

    def delete_object(self, **kw):
        self._begin("delete", kw)
        with self.lock:
            self.n += 1
            self.rows[kw["Key"]].insert(0, (f"v{self.n}", None))

    def list_object_versions(self, **kw):
        wrong = self._begin("list", kw)
        if wrong is not None:
            raise wrong if isinstance(wrong, S3Error) else NoAnswer()
        prefix, delimiter, after = kw["Prefix"], kw.get("Delimiter"), (kw.get("KeyMarker"), kw.get("VersionIdMarker"))
        with self.lock:
            rows = [(k, v, b, i == 0) for k in sorted(self.rows) if k.startswith(prefix) for i, (v, b) in enumerate(self.rows[k])]
        if after[0]:
            same = [i for i, r in enumerate(rows) if r[0] == after[0] and r[1] == after[1]]
            rows = rows[same[0] + 1:] if same else [r for r in rows if r[0] > after[0]]
        out, commons = {"Versions": [], "DeleteMarkers": [], "CommonPrefixes": []}, []
        while rows and sum(len(v) for v in out.values() if isinstance(v, list)) < self.page:
            k, v, b, newest = rows.pop(0)
            if delimiter and delimiter in k[len(prefix):]:
                common = prefix + k[len(prefix):].split(delimiter)[0] + delimiter
                if common <= (after[0] or ""):
                    continue
                if common not in commons:
                    commons.append(common)
                    out["CommonPrefixes"].append({"Prefix": common})
                rows = [r for r in rows if not r[0].startswith(common)]
                out["NextKeyMarker"], out["NextVersionIdMarker"] = common, None
                continue
            out["Versions" if b is not None else "DeleteMarkers"].append({"Key": k, "VersionId": v, "IsLatest": newest})
            out["NextKeyMarker"], out["NextVersionIdMarker"] = k, v
        out["IsTruncated"] = bool(rows)
        return {k: v for k, v in out.items() if v not in ([], None) and (rows or not k.startswith("Next"))}

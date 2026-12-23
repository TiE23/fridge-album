"""Shared fake-AWS harness for the Fridge Album server tests.

Both test files load the real Lambda sources against these fakes.
FakeTable.update_item understands generic SET/REMOVE/ADD expressions
(the subset the processor uses), including ExpressionAttributeNames.
"""
import sys, types, io, json, os

sys.modules["boto3"] = types.ModuleType("boto3")
dc = types.ModuleType("boto3.dynamodb")
cond = types.ModuleType("boto3.dynamodb.conditions")


class FakeAttr:
    def __init__(self, name):
        self.name = name

    def eq(self, v):
        return ("eq", self.name, v)


cond.Attr = FakeAttr
sys.modules["boto3.dynamodb"] = dc
sys.modules["boto3.dynamodb.conditions"] = cond

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)


class Body:
    def __init__(self, b):
        self.b = b

    def read(self):
        return self.b


class FakeS3:
    def __init__(self):
        self.store = {}

    def get_object(self, Bucket, Key):
        return {"Body": Body(self.store[Key])}

    def put_object(self, Bucket, Key, Body, **kw):
        self.store[Key] = Body if isinstance(Body, bytes) else Body

    def delete_object(self, Bucket, Key):
        self.store.pop(Key, None)

    def copy_object(self, Bucket, CopySource, Key):
        self.store[Key] = self.store[CopySource["Key"]]

    def list_objects_v2(self, Bucket, Prefix=""):
        return {"Contents": [{"Key": k} for k in sorted(self.store) if k.startswith(Prefix)]}

    def generate_presigned_url(self, op, Params, ExpiresIn=600):
        return f"https://presigned.example/{Params['Key']}?exp={ExpiresIn}"


class FakeTable:
    def __init__(self):
        self.items = {0: {"id": 0, "next_id": 0}}

    def get_item(self, Key):
        it = self.items.get(Key["id"])
        return {"Item": it} if it else {}

    def put_item(self, Item):
        self.items[Item["id"]] = dict(Item)

    def delete_item(self, Key):
        self.items.pop(Key["id"], None)

    def scan(self, FilterExpression=None):
        items = list(self.items.values())
        if FilterExpression:
            items = [i for i in items if i.get("status") == "active"]
        return {"Items": items}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues=None,
                    ExpressionAttributeNames=None, ReturnValues=None, **kw):
        it = self.items.setdefault(Key["id"], {"id": Key["id"]})
        vals = ExpressionAttributeValues or {}
        names = ExpressionAttributeNames or {}
        expr = UpdateExpression
        if expr.startswith("ADD next_id"):
            it["next_id"] = it.get("next_id", 0) + vals[":one"]
            return {"Attributes": it}
        set_part, _, remove_part = expr.partition(" REMOVE ")
        if set_part.startswith("SET "):
            for assign in set_part[4:].split(","):
                assign = assign.strip()
                if not assign:
                    continue
                path, _, vref = assign.partition("=")
                path = path.strip()
                path = names.get(path, path)
                it[path] = vals[vref.strip()]
        if remove_part:
            for attr in remove_part.split(","):
                it.pop(names.get(attr.strip(), attr.strip()), None)
        return {"Attributes": it}


class FakeSES:
    def __init__(self):
        self.sent = []

    def send_raw_email(self, RawMessage):
        self.sent.append(RawMessage["Data"])
        return {}


def load_processor(s3f, tblf, sesf):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "proc", os.path.join(SERVER_DIR, "src", "processor", "app.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.BUCKET = "b"
    mod.ALLOWLIST = {"alex@example.com", "mom@example.com"}
    mod.ADMINS = {"alex@example.com"}
    mod.ALLOWED = mod.ALLOWLIST | mod.ADMINS
    mod.s3 = lambda: s3f
    mod.table = lambda: tblf
    mod.ses = lambda: sesf
    return mod

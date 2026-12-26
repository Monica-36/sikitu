#!/usr/bin/env python3
"""Hospital patient records system. Needs only Python 3.8+ (no installs).
Run:  python3 server.py
Env:  PORT=8000  HOST=127.0.0.1  HMS_DB=hospital.db  CURRENCY=TZS  HTTPS=1 (set when served behind an HTTPS proxy)"""
import hashlib, json, os, re, secrets, sqlite3, time
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DB = os.environ.get("HMS_DB", "hospital.db")
PORT = int(os.environ.get("PORT", "8000"))
SECURE = os.environ.get("HTTPS") == "1"
CUR = os.environ.get("CURRENCY", "TZS")
SOUND_IDS = ("beep", "wh1", "wh2", "wh3", "wh4", "wh5", "di1", "di2", "di3", "di4", "di5",
             "ph1", "ph2", "ph3", "ph4", "ph5", "ph6", "ph7", "ph8")
MAXAMT = 10 ** 9
METHODS = ("Cash", "Mobile money", "Card", "Insurance", "Bank transfer")
LAB_TESTS = (("Malaria Rapid Test", 2000), ("Malaria BS (Blood Smear) Test", 1000), ("Urinalysis Test", 2000), ("Stool Analysis", 2000),
             ("VDRL Test", 5000), ("Hepatitis B Test", 5000), ("Urine Pregnancy Test (UPT)", 2000), ("Blood Grouping Test", 5000),
             ("Widal Test", 5000), ("H. Pylori Blood Test", 5000), ("H. Pylori Stool Test", 7000), ("H.V.S Test", 5000),
             ("HB Level Test", 4000), ("Glucose Level Test", 2000), ("H.I.V Test", 5000), ("Ultrasound", 20000))
RENAMES = (("Malaria Blood Smear Test", "Malaria BS (Blood Smear) Test"), ("Urinalysis", "Urinalysis Test"), ("UPT Test", "Urine Pregnancy Test (UPT)"),
           ("Blood Group Test", "Blood Grouping Test"), ("Hpylori Blood Test", "H. Pylori Blood Test"), ("Hpylori Stool Test", "H. Pylori Stool Test"),
           ("HVS Test", "H.V.S Test"), ("FBG/RBG Level Test", "Glucose Level Test"), ("HIV Test", "H.I.V Test"))
LAB_NAMES = {n.lower() for n, _ in LAB_TESTS}
TTL = 30 * 60  # session idle timeout (seconds)
HERE = os.path.dirname(os.path.abspath(__file__))
ROLES = ("admin", "doctor", "nurse", "reception", "lab", "billing", "pharmacist", "pharmbill", "sonographer", "management")
PERM = {"pat": {"reception", "nurse", "doctor"}, "notes": {"nurse", "doctor"}, "admin": {"admin"},
        "labread": {"nurse", "doctor"}, "laborder": {"doctor", "reception"}, "lab": {"lab", "sonographer"}, "bill": {"billing", "pharmbill"}, "rxwrite": {"doctor"}, "pharm": {"pharmacist", "pharmbill"},
        "register": {"reception", "nurse"}, "hand": {"pharmacist", "pharmbill", "billing"}, "handfin": {"pharmbill", "billing"}, "reports": {"admin", "management"}}
fails = {}


class Bad(Exception):
    pass


def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init():
    c = db()
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
      role TEXT NOT NULL, pw TEXT NOT NULL, active INTEGER DEFAULT 1, must_change INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS sessions(h TEXT PRIMARY KEY, uid INTEGER NOT NULL, exp REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS patients(id INTEGER PRIMARY KEY, name TEXT NOT NULL, dob TEXT, sex TEXT, phone TEXT,
      address TEXT, kin TEXT, allergies TEXT, status TEXT DEFAULT 'Outpatient', created REAL);
    CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY, pid INTEGER NOT NULL REFERENCES patients(id),
      uid INTEGER NOT NULL REFERENCES users(id), body TEXT NOT NULL, ts REAL);
    CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, ts REAL, user TEXT, action TEXT, target TEXT, ip TEXT);
    CREATE TABLE IF NOT EXISTS appts(id INTEGER PRIMARY KEY, pid INTEGER NOT NULL REFERENCES patients(id),
      doc INTEGER NOT NULL REFERENCES users(id), slot TEXT NOT NULL, reason TEXT, status TEXT DEFAULT 'Scheduled',
      booked_by INTEGER, created REAL);
    CREATE TABLE IF NOT EXISTS labs(id INTEGER PRIMARY KEY, pid INTEGER NOT NULL REFERENCES patients(id), test TEXT NOT NULL,
      ordered_by INTEGER NOT NULL, ordered REAL, result TEXT, unit TEXT, ref TEXT, flag TEXT, comment TEXT, done_by INTEGER, done REAL);
    CREATE TABLE IF NOT EXISTS prices(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, price INTEGER NOT NULL, active INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS invoices(id INTEGER PRIMARY KEY, pid INTEGER NOT NULL REFERENCES patients(id), created REAL,
      created_by INTEGER NOT NULL, void INTEGER DEFAULT 0, void_reason TEXT);
    CREATE TABLE IF NOT EXISTS inv_items(id INTEGER PRIMARY KEY, inv INTEGER NOT NULL REFERENCES invoices(id),
      descr TEXT NOT NULL, qty INTEGER NOT NULL, price INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, inv INTEGER NOT NULL REFERENCES invoices(id),
      amount INTEGER NOT NULL, method TEXT NOT NULL, ref TEXT, ts REAL, received_by INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS rx(id INTEGER PRIMARY KEY, pid INTEGER NOT NULL REFERENCES patients(id), drug TEXT NOT NULL,
      dose TEXT, freq TEXT, duration TEXT, qty TEXT, instr TEXT, status TEXT DEFAULT 'Active', note TEXT,
      rx_by INTEGER NOT NULL, created REAL, done_by INTEGER, done REAL);
    CREATE TABLE IF NOT EXISTS vitals(appt INTEGER PRIMARY KEY REFERENCES appts(id), pid INTEGER NOT NULL, sys INTEGER, dia INTEGER,
      pulse INTEGER, weight REAL, height REAL, bmi REAL, by_id INTEGER, ts REAL);
    CREATE TABLE IF NOT EXISTS handoffs(id INTEGER PRIMARY KEY, pid INTEGER NOT NULL REFERENCES patients(id), by_id INTEGER NOT NULL,
      ts REAL, seen INTEGER DEFAULT 0, done INTEGER DEFAULT 0, done_ts REAL);
    """)
    for t, col, ddl in (("invoices", "kind", "TEXT DEFAULT 'manual'"), ("invoices", "closed", "INTEGER DEFAULT 0"),
                        ("inv_items", "src", "TEXT"), ("inv_items", "ref", "INTEGER"), ("inv_items", "priced", "INTEGER DEFAULT 1"),
                        ("inv_items", "voided", "INTEGER DEFAULT 0"), ("inv_items", "void_reason", "TEXT"), ("prices", "category", "TEXT"),
                        ("labs", "cancelled", "INTEGER DEFAULT 0"), ("labs", "seen", "INTEGER DEFAULT 0"),
                        ("labs", "sent_ts", "REAL"), ("labs", "sent", "INTEGER DEFAULT 0"), ("labs", "dr_seen", "INTEGER DEFAULT 0"),
                        ("rx", "seen", "INTEGER DEFAULT 0"), ("labs", "for_doc", "INTEGER DEFAULT 0"), ("labs", "fields", "TEXT"), ("vitals", "temp", "REAL"), ("labs", "not_done", "INTEGER DEFAULT 0"),
                        ("users", "sound", "TEXT DEFAULT 'beep'"), ("users", "sound_on", "INTEGER DEFAULT 1"),
                        ("appts", "direct", "INTEGER DEFAULT 0")):
        if col not in [r[1] for r in c.execute(f"PRAGMA table_info({t})")]:
            c.execute(f"ALTER TABLE {t} ADD COLUMN {col} {ddl}")
            if (t, col) == ("labs", "sent"):  # results entered before this feature count as already sent
                c.execute("UPDATE labs SET sent=1, sent_ts=done WHERE result IS NOT NULL")
            if (t, col) == ("rx", "seen"):  # prescriptions that already exist are not "new"
                c.execute("UPDATE rx SET seen=1")
            if (t, col) == ("labs", "for_doc"):  # earlier tests were all ordered by doctors: notify that doctor
                c.execute("UPDATE labs SET for_doc=ordered_by")
            if (t, col) == ("labs", "dr_seen"):
                c.execute("UPDATE labs SET dr_seen=1 WHERE sent=1")
    for old, new in RENAMES:  # tests keep their price, id and history; only the name changes
        if not c.execute("SELECT 1 FROM prices WHERE lower(name)=lower(?)", (new,)).fetchone():
            c.execute("UPDATE prices SET name=? WHERE lower(name)=lower(?)", (new, old))
        c.execute("UPDATE labs SET test=? WHERE lower(test)=lower(?)", (new, old))
    for nm, pr in LAB_TESTS:  # the facility's lab test list; existing prices are never overwritten
        if c.execute("SELECT 1 FROM prices WHERE lower(name)=lower(?)", (nm,)).fetchone():
            c.execute("UPDATE prices SET category='lab' WHERE lower(name)=lower(?) AND COALESCE(category,'')=''", (nm,))
        else:
            c.execute("INSERT INTO prices(name,price,category) VALUES(?,?,'lab')", (nm, pr))
    for row in c.execute("SELECT DISTINCT it.inv FROM inv_items it JOIN invoices i ON i.id=it.inv "
                         "WHERE it.src='reg' AND it.voided=0 AND i.closed=0 AND i.void=0").fetchall():
        c.execute("UPDATE inv_items SET voided=1, void_reason='Registration fee removed' WHERE inv=? AND src='reg' AND voided=0", (row[0],))
        t = c.execute(f"SELECT {TOT} AS total, {PAID} AS paid FROM invoices i WHERE i.id=?", (row[0],)).fetchone()
        if t["paid"] > t["total"]:  # money was already taken for it: keep the line, it needs a refund
            c.execute("UPDATE inv_items SET voided=0, void_reason=NULL WHERE inv=? AND src='reg' AND void_reason='Registration fee removed'", (row[0],))
    if c.execute("PRAGMA user_version").fetchone()[0] < 1:  # the consultation fee is TZS 1,000
        if c.execute("SELECT 1 FROM prices WHERE lower(name)='consultation'").fetchone():
            c.execute("UPDATE prices SET price=1000 WHERE lower(name)='consultation'")
        else:
            c.execute("INSERT INTO prices(name,price,category) VALUES('Consultation',1000,'service')")
        c.execute("UPDATE inv_items SET price=1000, priced=1 WHERE src='appt' AND priced=0 AND voided=0 "
                  "AND inv IN (SELECT id FROM invoices WHERE closed=0 AND void=0)")
        c.execute("PRAGMA user_version=1")
    if c.execute("PRAGMA user_version").fetchone()[0] < 2:  # consultation and registration are services, not medicines a doctor can prescribe
        c.execute("UPDATE prices SET category='service' WHERE lower(name) IN ('consultation','registration') AND COALESCE(category,'')=''")
        c.execute("PRAGMA user_version=2")
    for r in c.execute("SELECT name,price FROM prices WHERE active=1").fetchall():  # bill lines still waiting for a price that is on the list now
        reprice_open(c, r["name"], r["price"])
    c.commit()
    c.close()


def hpw(p, salt=None):
    salt = salt or secrets.token_bytes(16)
    return salt.hex() + "$" + hashlib.scrypt(p.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()


def chk(p, stored):
    salt, h = stored.split("$")
    return secrets.compare_digest(hpw(p, bytes.fromhex(salt)).split("$")[1], h)


def log(d, user, action, target="", ip=""):
    d.execute("INSERT INTO audit(ts,user,action,target,ip) VALUES(?,?,?,?,?)", (time.time(), user, action, target, ip))


def client_now(b):
    """The current local time at the person's computer (their browser tells us its time-zone offset), as 'YYYY-MM-DD HH:MM'."""
    try:
        tzo = int(b.get("tzo"))
        if abs(tzo) <= 14 * 60:
            return (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=tzo)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        pass
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def age_of(dob):
    try:
        y, m, dd = map(int, dob.split("-"))
        t = date.today()
        return t.year - y - ((t.month, t.day) < (m, dd))
    except Exception:
        return None


def dob_from_age(n):
    t = date.today()
    try:
        return date(t.year - n, t.month, t.day).isoformat()
    except ValueError:
        return date(t.year - n, t.month, 28).isoformat()


def clean(b, old_dob=None):
    s = lambda k, n: str(b.get(k) or "").strip()[:n]
    d = {"name": s("name", 100), "dob": s("dob", 10), "sex": s("sex", 10), "phone": s("phone", 30),
         "address": s("address", 200), "kin": s("kin", 150), "status": s("status", 20)}
    if not d["name"]:
        raise Bad("Enter the patient's full name.")
    if str(b.get("age") if b.get("age") is not None else "").strip() != "":
        a = num(b.get("age"), 0, 120, "Enter the patient's age in years (0 to 120).")
        d["dob"] = old_dob if old_dob and age_of(old_dob) == a else dob_from_age(a)  # an unchanged age keeps the stored date
    elif not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d["dob"]):
        raise Bad("Enter the patient's age in years (0 to 120).")
    if d["sex"] not in ("Female", "Male", "Other"):
        raise Bad("Choose the patient's sex.")
    if d["status"] not in ("Outpatient", "Admitted", "Discharged"):
        raise Bad("Choose a valid status.")
    return d


def num(v, lo, hi, msg):
    if isinstance(v, str) and v.strip().isdigit():
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise Bad(msg)
    return v


TOT = "COALESCE((SELECT SUM(qty*price) FROM inv_items WHERE inv=i.id AND voided=0),0)"
UNP = "(SELECT COUNT(*) FROM inv_items WHERE inv=i.id AND voided=0 AND priced=0)"
PAID = "COALESCE((SELECT SUM(amount) FROM payments WHERE inv=i.id),0)"


def status(void, total, paid, unp=0):
    return "Void" if void else "Needs prices" if unp else "Paid" if paid >= total else "Part paid" if paid else "Unpaid"


def service_paid(d, src, ref):
    row = d.execute(
        "SELECT i.id FROM invoices i JOIN inv_items it ON it.inv=i.id "
        "WHERE it.src=? AND it.ref=? AND it.voided=0 AND i.void=0 LIMIT 1", (src, ref)).fetchone()
    if not row:
        return False
    iid = row["id"]
    total = d.execute("SELECT COALESCE(SUM(qty*price),0) FROM inv_items WHERE inv=? AND voided=0", (iid,)).fetchone()[0]
    paid = d.execute("SELECT COALESCE(SUM(amount),0) FROM payments WHERE inv=?", (iid,)).fetchone()[0]
    return bool(total and paid >= total)


def charge(d, pid, uid, descr, src, ref):
    """Add a service to the patient's open visit bill (creating the bill if needed). Price comes from the price list."""
    r = d.execute("SELECT id FROM invoices WHERE pid=? AND kind='visit' AND closed=0 AND void=0 ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
    iid = r["id"] if r else d.execute("INSERT INTO invoices(pid,created,created_by,kind) VALUES(?,?,?,'visit')",
                                      (pid, time.time(), uid)).lastrowid
    pr = d.execute("SELECT price FROM prices WHERE lower(name)=lower(?) AND active=1", (descr,)).fetchone()
    d.execute("INSERT INTO inv_items(inv,descr,qty,price,src,ref,priced) VALUES(?,?,?,?,?,?,?)",
              (iid, descr[:100], 1, pr["price"] if pr else 0, src, ref, 1 if pr else 0))


def uncharge(d, src, ref, un, ip, why="Service cancelled"):
    """Take a cancelled or not-done service off the bill. Returns (ok, amount removed).
    Nothing is removed from a concluded bill, or when payments already exceed the new total."""
    it = d.execute("SELECT it.id,it.inv,it.qty,it.price,i.closed FROM inv_items it JOIN invoices i ON i.id=it.inv "
                   "WHERE it.src=? AND it.ref=? AND it.voided=0", (src, ref)).fetchone()
    if not it:
        return True, 0
    if it["closed"]:
        return False, 0
    d.execute("UPDATE inv_items SET voided=1, void_reason=? WHERE id=?", (why, it["id"]))
    t = d.execute(f"SELECT {TOT} AS total, {PAID} AS paid FROM invoices i WHERE i.id=?", (it["inv"],)).fetchone()
    if t["paid"] > t["total"]:
        d.execute("UPDATE inv_items SET voided=0, void_reason=NULL WHERE id=?", (it["id"],))
        log(d, un, "charge_remove_skipped", f"INV-{it['inv']:05d}", ip)
        return False, 0
    return True, it["qty"] * it["price"]


def inv_detail(d, iid):
    i = d.execute(f"SELECT i.*,p.name AS patient_name,u.name AS by_name,{TOT} AS total,{PAID} AS paid FROM invoices i "
                  "JOIN patients p ON p.id=i.pid JOIN users u ON u.id=i.created_by WHERE i.id=?", (iid,)).fetchone()
    if not i:
        return None
    out = dict(i)
    out["items"] = [dict(x) for x in d.execute("SELECT id,descr,qty,price,src,priced,voided,void_reason FROM inv_items WHERE inv=? ORDER BY id", (iid,))]
    out["unpriced"] = sum(1 for x in out["items"] if not x["voided"] and not x["priced"])
    out["status"] = status(i["void"], i["total"], i["paid"], out["unpriced"])
    out["balance"] = i["total"] - i["paid"]
    out["payments"] = [dict(x) for x in d.execute(
        "SELECT pm.amount,pm.method,pm.ref,pm.ts,u.name AS by_name FROM payments pm "
        "JOIN users u ON u.id=pm.received_by WHERE pm.inv=? ORDER BY pm.id", (iid,))]
    return out


FLAGS = ("Normal", "High", "Low", "Critical", "Abnormal", "Invalid")
PNN = ["Positive", "Negative", "Invalid"]
MPS = ["MP’s seen", "No MP’s seen"]
SAMPLES = ["Fasting (FBG)", "Random (RBG)"]
# glucose, mmol/l: low below 3.9; high above 6.0 fasting (WHO: 6.1 and over) or above 7.7 random (7.8 and over)
GLU_RANGE = {"Fasting (FBG)": (3.9, 6.0), "Random (RBG)": (3.9, 7.7)}


def fld(key, label, kind="text", **kw):
    return dict(key=key, label=label, type=kind, **kw)


FORMS = {
    "us": [fld("scan", "Scan type / area scanned", hint="e.g. Abdominal, Pelvic, Obstetric"), fld("findings", "Findings", "longtext", required=True),
           fld("impression", "Impression", "longtext")],
    "pnn": [fld("result", "Result", "choice", options=PNN, required=True)],
    "mp": [fld("result", "Result", "choice", options=MPS, required=True)],
    "hb": [fld("value", "HB level", "number", unit="g/dl", min=1, max=25, required=True)],
    "glu": [fld("sample", "Sample type", "choice", options=SAMPLES, required=True),
            fld("value", "Glucose level", "number", unit="mmol/l", min=0.5, max=60, required=True)],
    "hvs": [fld("findings", "Findings", "longtext", required=True)],
    "stool": [fld("macro", "Macroscopic findings", "longtext"), fld("micro", "Microscopic findings", "longtext")],
    "bg": [fld("group", "Blood group", hint="A, B, AB or O", required=True), fld("rh", "Rhesus factor", hint="Positive or Negative", required=True)],
    "urine": [fld("macro", "Macroscopic examination", "longtext"), fld("leuco", "Leucocytes"), fld("blood", "Blood"), fld("ph", "pH"),
              fld("sg", "S.G"), fld("protein", "Protein"), fld("ketones", "Ketones"), fld("glucose", "Glucose"),
              fld("urobilinogen", "Urobilinogen"), fld("bilirubin", "Bilirubin"), fld("nitrates", "Nitrates"),
              fld("micro", "Microscopic examination", "longtext")],
}
TEST_FORM = {"ultrasound": "us", "malaria rapid test": "pnn", "malaria rapid tests": "pnn", "malaria bs (blood smear) test": "mp", "malaria blood smear test": "mp",
             "urine pregnancy test (upt)": "pnn", "upt test": "pnn", "vdrl test": "pnn", "hepatitis b test": "pnn", "widal test": "pnn",
             "h. pylori blood test": "pnn", "hpylori blood test": "pnn", "h. pylori stool test": "pnn", "hpylori stool test": "pnn",
             "h.i.v test": "pnn", "hiv test": "pnn", "h.v.s test": "hvs", "hvs test": "hvs", "stool analysis": "stool",
             "blood grouping test": "bg", "blood group test": "bg", "urinalysis test": "urine", "urinalysis": "urine",
             "hb level test": "hb", "glucose level test": "glu", "fbg/rbg level test": "glu"}


def form_key(test):
    return TEST_FORM.get(str(test or "").strip().lower(), "generic")  # tests added later use a plain result box


def hb_range(age, sex):
    """HB in g/dl. The low limits are the WHO anaemia thresholds; the upper limits are usual laboratory reference limits."""
    if age is None or age < 1:
        return None  # infants under a year change too fast for one range
    if age >= 15:
        return (13.0, 17.0) if sex == "Male" else (12.0, 15.5) if sex == "Female" else (12.0, 17.0)
    if age >= 12:
        return (12.0, 15.5)
    if age >= 5:
        return (11.5, 15.5)
    return (11.0, 14.0)


def lab_form(test, dob, sex):
    k, rng = form_key(test), {}
    if k == "hb":
        r = hb_range(age_of(dob) if dob else None, sex)
        rng = {"low": r[0], "high": r[1]} if r else {"manual": True}
    elif k == "glu":
        rng = {sm: list(v) for sm, v in GLU_RANGE.items()}
    return {"key": k, "fields": FORMS.get(k, []), "ranges": rng}


def lab_rows(test, fields, result, unit):
    k = form_key(test)
    if k == "generic" or not fields:
        return [{"label": "Result", "value": (result or "") + (" " + unit if unit else "")}]
    rows = []
    for f in FORMS[k]:
        v = fields.get(f["key"])
        if v not in (None, ""):
            rows.append({"label": f["label"], "value": str(v) + (" " + f["unit"] if f["type"] == "number" else "")})
    return rows


def lab_decorate(x, dob=None, sex=None, form=False):
    raw = x.get("fields")
    x["fields"] = json.loads(raw) if isinstance(raw, str) and raw else None
    if x.get("result") is not None:
        x["rows"] = lab_rows(x["test"], x["fields"], x["result"], x.get("unit"))
    if x.get("not_done"):
        x["rows"] = [{"label": "Status", "value": "NOT DONE"}, {"label": "Reason", "value": x.get("comment") or ""}]
    if form:
        x["form"] = lab_form(x["test"], dob, sex)


def build_result(test, b, dob, sex):
    """Check what the lab entered for this test and work out the result text, unit, reference range and flag."""
    k = form_key(test)
    fl = lambda v, n=500: str(v if v is not None else "").strip()[:n]
    if k == "generic":
        res = fl(b.get("result"), 200)
        if not res:
            raise Bad("Enter the result.")
        if b.get("flag") not in FLAGS:
            raise Bad("Choose a flag.")
        return res, fl(b.get("unit"), 30), fl(b.get("ref"), 60), b["flag"], fl(b.get("comment"), 300), None
    inp = b.get("fields") if isinstance(b.get("fields"), dict) else {}
    out = {}
    for f in FORMS[k]:
        v = fl(inp.get(f["key"]), 2000 if f["type"] == "longtext" else 200)
        if f["type"] == "choice":
            if v and v not in f["options"]:
                raise Bad(f"Choose one of the options for {f['label'].lower()}.")
            if not v and f.get("required"):
                raise Bad(f"Choose the {f['label'].lower()}.")
        elif f["type"] == "number" and v:
            try:
                x = float(v)
            except ValueError:
                raise Bad(f"{f['label']} must be a number.")
            if not f["min"] <= x <= f["max"]:
                raise Bad(f"{f['label']} must be between {f['min']:g} and {f['max']:g} {f['unit']}.")
            v = f"{round(x, 2):g}"
        if not v and f.get("required"):
            raise Bad(f"Enter the {f['label'].lower()}.")
        out[f["key"]] = v
    if not any(out.values()):
        raise Bad("Enter at least one finding.")
    unit, ref, flag = "", "", None
    if k == "pnn":
        flag = {"Positive": "Abnormal", "Negative": "Normal", "Invalid": "Invalid"}[out["result"]]
    elif k == "mp":
        flag = "Abnormal" if out["result"] == MPS[0] else "Normal"
    elif k in ("hb", "glu"):
        x, unit = float(out["value"]), FORMS[k][-1]["unit"]
        if k == "hb":
            rng = hb_range(age_of(dob) if dob else None, sex)
            if rng:
                ref = f"{rng[0]:.1f}–{rng[1]:.1f} g/dl"
            else:
                if b.get("flag") not in ("Low", "Normal", "High"):
                    raise Bad("Choose Low, Normal or High. There is no automatic range for an infant under 1 year.")
                flag = b["flag"]
        else:
            rng = GLU_RANGE[out["sample"]]
            ref = f"{out['sample'].split()[0]} {rng[0]:.1f}–{rng[1]:.1f} mmol/l"
        if rng:
            flag = "Low" if x < rng[0] else "High" if x > rng[1] else "Normal"
    if k in ("pnn", "mp"):
        res = out["result"]
    elif k in ("hb", "glu"):
        res = out["value"]
    else:
        res = "; ".join(f"{f['label']}: {out[f['key']]}" for f in FORMS[k] if out[f["key"]])
    return res, unit, ref, flag, "", out


def dept_cond(dept, col="l.test"):
    """Ultrasound is reported by the sonographer; every other test by the lab."""
    return f"lower({col}) {'IN' if dept == 'sono' else 'NOT IN'} ('ultrasound')"


def vit_flags(sys_, dia, temp, age):
    """Blood pressure (adults, mmHg): hypertensive from 140/90, hypotensive below 90/60. Temperature (C): low below 36.0, high from 37.5."""
    bp = None
    if sys_ is not None and dia is not None and age is not None and age >= 18:
        bp = "Hypertensive" if sys_ >= 140 or dia >= 90 else "Hypotensive" if sys_ < 90 or dia < 60 else "Normal"
    tf = None if temp is None else "Low" if temp < 36.0 else "High" if temp >= 37.5 else "Normal"
    return {"bp_flag": bp, "temp_flag": tf}


def finish_handoffs(d, pid):
    d.execute("UPDATE handoffs SET done=1, done_ts=? WHERE pid=? AND done=0", (time.time(), pid))


def handoff_state(d, pid):
    """Where the doctor's 'send to pharmacy and billing' stands for this patient.
    Once sent, it stays locked until there is a new appointment or new lab results (sent to the doctor) after that send."""
    h = d.execute("SELECT h.ts,h.done,u.name AS doc_name FROM handoffs h JOIN users u ON u.id=h.by_id WHERE h.pid=? ORDER BY h.id DESC LIMIT 1", (pid,)).fetchone()
    if not h:
        return None
    new = (d.execute("SELECT 1 FROM appts WHERE pid=? AND status!='Cancelled' AND created>? LIMIT 1", (pid, h["ts"])).fetchone()
           or d.execute("SELECT 1 FROM labs WHERE pid=? AND sent=1 AND cancelled=0 AND sent_ts>? LIMIT 1", (pid, h["ts"])).fetchone())
    return {"ts": h["ts"], "doc_name": h["doc_name"], "open": not h["done"], "locked": (not h["done"]) or not new}


def handoff_list(d):
    """Patients the doctor has sent to pharmacy and billing who are not finished yet."""
    out = []
    for r in d.execute("SELECT h.id,h.pid,h.ts,h.seen,p.name,p.dob,p.sex,u.name AS doc_name FROM handoffs h JOIN patients p ON p.id=h.pid "
                       "JOIN users u ON u.id=h.by_id WHERE h.done=0 ORDER BY h.id").fetchall():
        x = dict(r)
        iv = d.execute("SELECT id FROM invoices WHERE pid=? AND kind='visit' AND closed=0 AND void=0 ORDER BY id DESC LIMIT 1", (x["pid"],)).fetchone()
        x["inv"] = iv["id"] if iv else None
        out.append(x)
    return out


MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
SERVICES = ("Laboratory", "Ultrasound", "Consultation", "Medicines", "Other services")


def p_range(kind, d0):
    """First and last day of the week (Monday to Sunday), month, quarter or year that contains d0."""
    if kind == "week":
        s0 = d0 - timedelta(days=d0.weekday())
        return s0, s0 + timedelta(days=6)
    if kind == "month":
        s0 = d0.replace(day=1)
        return s0, (s0.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    if kind == "quarter":
        q = (d0.month - 1) // 3
        return date(d0.year, q * 3 + 1, 1), (date(d0.year, q * 3 + 3, 28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return date(d0.year, 1, 1), date(d0.year, 12, 31)


def p_label(kind, a, z):
    if kind == "week":
        return f"{DAYS[a.weekday()]} {a.day} {MONTHS[a.month - 1][:3]} – {DAYS[z.weekday()]} {z.day} {MONTHS[z.month - 1][:3]} {z.year}"
    if kind == "month":
        return f"{MONTHS[a.month - 1]} {a.year}"
    if kind == "quarter":
        return f"Q{(a.month - 1) // 3 + 1} {a.year} ({MONTHS[a.month - 1][:3]}–{MONTHS[z.month - 1][:3]})"
    return str(a.year)


def ep_bounds(a, z, tzo):
    """Start and end of the period as timestamps, using the local midnight of the person asking (tzo = minutes behind UTC)."""
    base = datetime(1970, 1, 1)
    return ((datetime(a.year, a.month, a.day) - base).total_seconds() + tzo * 60,
            (datetime(z.year, z.month, z.day) - base).total_seconds() + 86400 + tzo * 60)


def service_of(src, descr):
    if src == "lab":
        return "Ultrasound" if str(descr).strip().lower() == "ultrasound" else "Laboratory"
    return {"appt": "Consultation", "rx": "Medicines"}.get(src, "Other services")


def collected(d, t0, t1):
    """Money received in the period, split by service. A payment is shared across the services on its bill in proportion to their prices."""
    cats, methods, total, cache = {k: 0.0 for k in SERVICES}, {}, 0, {}
    for pm in d.execute("SELECT pm.inv,pm.amount,pm.method FROM payments pm JOIN invoices i ON i.id=pm.inv WHERE pm.ts>=? AND pm.ts<? AND i.void=0", (t0, t1)):
        total += pm["amount"]
        methods[pm["method"]] = methods.get(pm["method"], 0) + pm["amount"]
        if pm["inv"] not in cache:
            parts = {}
            for it in d.execute("SELECT src,descr,qty*price AS amt FROM inv_items WHERE inv=? AND voided=0", (pm["inv"],)):
                c = service_of(it["src"], it["descr"])
                parts[c] = parts.get(c, 0) + it["amt"]
            cache[pm["inv"]] = parts
        parts = cache[pm["inv"]]
        whole = sum(parts.values())
        if whole <= 0:
            cats["Other services"] += pm["amount"]
        else:
            for c, v in parts.items():
                cats[c] += pm["amount"] * v / whole
    out = {k: int(round(v)) for k, v in cats.items()}
    gap = total - sum(out.values())
    if gap and total:
        out[max(out, key=out.get)] += gap
    return out, methods, total


def tests_by_doctor(d, t0, t1):
    """Tests ordered in the period, credited to the doctor who ordered them (or, for reception orders, the patient's appointment doctor)."""
    rows = {}
    for r in d.execute(
            "SELECT CASE WHEN o.role='doctor' THEN l.ordered_by WHEN l.for_doc>0 THEN l.for_doc ELSE 0 END AS doc, lower(l.test)='ultrasound' AS scan, "
            "(l.cancelled=1 OR l.not_done=1) AS lost, COALESCE((SELECT MAX(qty*price) FROM inv_items WHERE src='lab' AND ref=l.id),0) AS price "
            "FROM labs l JOIN users o ON o.id=l.ordered_by WHERE l.ordered>=? AND l.ordered<?", (t0, t1)):
        x = rows.setdefault(r["doc"], {"labs": 0, "scans": 0, "total": 0, "lost": 0})
        x["scans" if r["scan"] else "labs"] += 1
        x["total"] += r["price"]
        if r["lost"]:
            x["lost"] += r["price"]
    return rows


def report_light(d, a, z, t0, t1):
    f, t = a.isoformat(), z.isoformat()
    visited = d.execute("SELECT COUNT(*) FROM (SELECT pid FROM appts WHERE substr(slot,1,10) BETWEEN ? AND ? AND status NOT IN ('Cancelled','No-show') "
                        "UNION SELECT pid FROM labs WHERE ordered>=? AND ordered<? AND cancelled=0 "
                        "UNION SELECT pid FROM rx WHERE created>=? AND created<? AND status!='Cancelled')", (f, t, t0, t1, t0, t1)).fetchone()[0]
    appts = d.execute("SELECT COUNT(*) FROM appts WHERE substr(slot,1,10) BETWEEN ? AND ?", (f, t)).fetchone()[0]
    paid = d.execute("SELECT COALESCE(SUM(pm.amount),0) FROM payments pm JOIN invoices i ON i.id=pm.inv WHERE pm.ts>=? AND pm.ts<? AND i.void=0", (t0, t1)).fetchone()[0]
    net = sum(x["total"] - x["lost"] for x in tests_by_doctor(d, t0, t1).values())
    return {"visited": visited, "appointments": appts, "collected": paid, "tests_net": net}


def report_full(d, kind, a, z, t0, t1, tzo=0):
    f, t = a.isoformat(), z.isoformat()
    out = {"period": kind, "from": f, "to": t, "label": p_label(kind, a, z),
           "prev": (a - timedelta(days=1)).isoformat(), "next": (z + timedelta(days=1)).isoformat()}
    light = report_light(d, a, z, t0, t1)
    out["patients"] = {"visited": light["visited"], "new": d.execute("SELECT COUNT(*) FROM patients WHERE created>=? AND created<?", (t0, t1)).fetchone()[0]}
    ap = d.execute("SELECT COUNT(*), COALESCE(SUM(status='Completed'),0), COALESCE(SUM(status='Scheduled'),0), COALESCE(SUM(status='Cancelled'),0), "
                   "COALESCE(SUM(status='No-show'),0) FROM appts WHERE substr(slot,1,10) BETWEEN ? AND ?", (f, t)).fetchone()
    out["appointments"] = {"total": ap[0], "completed": ap[1], "scheduled": ap[2], "cancelled": ap[3], "no_show": ap[4]}
    cats, methods, total = collected(d, t0, t1)
    out["revenue"] = {"total": total, "by_service": [{"name": k, "amount": cats[k]} for k in SERVICES],
                      "by_method": [{"name": k, "amount": v} for k, v in sorted(methods.items(), key=lambda kv: -kv[1])]}
    appt_by = {r["doc"]: r for r in d.execute(
        "SELECT doc, COUNT(*) AS total, COALESCE(SUM(status='Completed'),0) AS completed, COALESCE(SUM(status='Scheduled'),0) AS scheduled, "
        "COALESCE(SUM(status='Cancelled'),0) AS cancelled, COALESCE(SUM(status='No-show'),0) AS no_show FROM appts "
        "WHERE substr(slot,1,10) BETWEEN ? AND ? GROUP BY doc", (f, t))}
    tests = tests_by_doctor(d, t0, t1)
    docs = []
    for u in d.execute("SELECT id,name,active FROM users WHERE role='doctor' ORDER BY name"):
        ar, tt = appt_by.get(u["id"]), tests.get(u["id"])
        if not u["active"] and not ar and not tt:
            continue
        docs.append({"id": u["id"], "name": u["name"] + ("" if u["active"] else " (inactive)"),
                     "appointments": dict(ar) if ar else {"total": 0, "completed": 0, "scheduled": 0, "cancelled": 0, "no_show": 0},
                     "tests": tt or {"labs": 0, "scans": 0, "total": 0, "lost": 0}})
    if 0 in tests:
        docs.append({"id": 0, "name": "Ordered by reception (no doctor linked)", "appointments": None, "tests": tests[0]})
    out["doctors"] = docs
    n = {"week": 8, "month": 12, "quarter": 8, "year": 5}[kind]
    spans = [(a, z)]
    for _ in range(n - 1):
        a2, z2 = p_range(kind, spans[0][0] - timedelta(days=1))
        spans.insert(0, (a2, z2))
    out["trend"] = []
    for a2, z2 in spans:
        b0, b1 = ep_bounds(a2, z2, tzo)
        out["trend"].append({"label": p_label(kind, a2, z2), "from": a2.isoformat(), **report_light(d, a2, z2, b0, b1)})
    return out


PRICE_MSG = "Prices can only be changed in the Price list. On a bill you can change the quantity."


def list_price(d, name):
    r = d.execute("SELECT name,price FROM prices WHERE lower(name)=lower(?) AND active=1", (str(name or "").strip(),)).fetchone()
    return (r["name"], r["price"]) if r else None


def same_price(raw, actual):
    if raw is None or str(raw).strip() == "":
        return True
    try:
        return int(float(str(raw))) == actual
    except ValueError:
        return False


def reprice_open(d, name, price):
    """A price just added or changed in the Price list fills in bill lines that were waiting for it (open bills only)."""
    return d.execute("UPDATE inv_items SET price=?, priced=1 WHERE priced=0 AND voided=0 AND lower(descr)=lower(?) AND inv IN "
                     "(SELECT id FROM invoices WHERE closed=0 AND void=0)", (price, name)).rowcount


class H(BaseHTTPRequestHandler):
    _db = None

    def log_message(self, *a):
        pass

    def out(self, code, obj, ctype="application/json", extra=()):
        if self._db is not None:
            self._db.commit()  # save changes before the reply goes out
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        for k, v in [("Content-Type", ctype), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"),
                     ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                     ("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                      "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'")] + list(extra):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def err(self, code, msg):
        self.out(code, {"error": msg})

    def ip(self):
        return self.client_address[0]

    def pub(self, u):
        return {**{k: u[k] for k in ("id", "username", "name", "role", "must_change")}, "currency": CUR,
                "sound": u["sound"] or "beep", "sound_on": 1 if u["sound_on"] is None else u["sound_on"]}

    def auth(self):
        m = SimpleCookie(self.headers.get("Cookie", "")).get("sid")
        if not m:
            return None
        h = hashlib.sha256(m.value.encode()).hexdigest()
        with db() as d:
            u = d.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.uid WHERE s.h=? AND s.exp>? AND u.active=1",
                          (h, time.time())).fetchone()
            if u:
                d.execute("UPDATE sessions SET exp=? WHERE h=?", (time.time() + TTL, h))
        return u

    def do_GET(self):
        self.go("GET")

    def do_POST(self):
        self.go("POST")

    def do_PUT(self):
        self.go("PUT")

    def go(self, method):
        self._db = None
        try:
            url = urlparse(self.path)
            p = url.path
            if not p.startswith("/api/"):
                if method == "GET" and p == "/":
                    with open(os.path.join(HERE, "index.html"), "rb") as f:
                        return self.out(200, f.read(), "text/html; charset=utf-8")
                if method == "GET" and p == "/logo.png" and os.path.exists(os.path.join(HERE, "logo.png")):
                    with open(os.path.join(HERE, "logo.png"), "rb") as f:
                        return self.out(200, f.read(), "image/png")
                return self.err(404, "Not found")
            if method != "GET" and self.headers.get("X-Requested-With") != "fetch":
                return self.err(403, "Blocked")
            n = int(self.headers.get("Content-Length") or 0)
            if n > 100000:
                return self.err(413, "Request too large")
            body = json.loads(self.rfile.read(n)) if n else {}
            if not isinstance(body, dict):
                raise Bad("Bad request")
            if p == "/api/login" and method == "POST":
                return self.login(body)
            u = self.auth()
            if not u:
                return self.err(401, "Session expired. Sign in again.")
            if u["must_change"] and p not in ("/api/me", "/api/password", "/api/logout"):
                return self.err(403, "Change your password first.")
            self.route(method, p, body, parse_qs(url.query), u)
        except Bad as e:
            self.err(400, str(e))
        except PermissionError:
            self.err(403, "Your role does not allow this.")
        except ValueError:
            self.err(400, "Bad request")
        except Exception as e:
            print("ERROR", repr(e))
            self.err(500, "Server error")

    def login(self, b):
        un = str(b.get("username", "")).strip().lower()[:50]
        key = (un, self.ip())
        f = fails.get(key, (0, 0))
        if f[0] >= 5 and time.time() - f[1] >= 300:
            f = (0, 0)
        if f[0] >= 5:
            return self.err(429, "Too many attempts. Try again in 5 minutes.")
        with db() as d:
            self._db = d
            u = d.execute("SELECT * FROM users WHERE username=? AND active=1", (un,)).fetchone()
            if not (u and chk(str(b.get("password", "")), u["pw"])):
                fails[key] = (f[0] + 1, time.time())
                log(d, un, "login_failed", "", self.ip())
                return self.err(401, "Wrong username or password.")
            fails.pop(key, None)
            d.execute("DELETE FROM sessions WHERE exp<?", (time.time(),))
            tok = secrets.token_urlsafe(32)
            d.execute("INSERT INTO sessions VALUES(?,?,?)", (hashlib.sha256(tok.encode()).hexdigest(), u["id"], time.time() + TTL))
            log(d, un, "login", "", self.ip())
        ck = f"sid={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={TTL}" + ("; Secure" if SECURE else "")
        self.out(200, self.pub(u), extra=[("Set-Cookie", ck)])

    def route(self, m, p, b, q, u):
        r, ip, un = u["role"], self.ip(), u["username"]

        def need(k):
            if r not in PERM[k]:
                raise PermissionError

        with db() as d:
            self._db = d
            if p == "/api/me":
                return self.out(200, self.pub(u))
            if p == "/api/logout":
                m_ = SimpleCookie(self.headers.get("Cookie", ""))["sid"].value
                d.execute("DELETE FROM sessions WHERE h=?", (hashlib.sha256(m_.encode()).hexdigest(),))
                log(d, un, "logout", "", ip)
                return self.out(200, {}, extra=[("Set-Cookie", "sid=; Max-Age=0; Path=/; HttpOnly")])
            if p == "/api/password" and m == "POST":
                new = str(b.get("new", ""))
                if not chk(str(b.get("old", "")), u["pw"]):
                    raise Bad("Current password is wrong.")
                if not new:
                    raise Bad("Enter a new password.")
                d.execute("UPDATE users SET pw=?, must_change=0 WHERE id=?", (hpw(new), u["id"]))
                log(d, un, "password_changed", "", ip)
                return self.out(200, {})
            if p == "/api/sound" and m == "POST":
                snd, on = b.get("sound"), b.get("on")
                if snd is not None:
                    if snd not in SOUND_IDS:
                        raise Bad("Choose one of the listed sounds.")
                    d.execute("UPDATE users SET sound=? WHERE id=?", (snd, u["id"]))
                if on is not None:
                    d.execute("UPDATE users SET sound_on=? WHERE id=?", (1 if on in (True, 1, "1", "true") else 0, u["id"]))
                return self.out(200, {})
            if p == "/api/patients" and m == "GET":
                need("pat")
                s = q.get("q", [""])[0].strip()[:50]
                g = re.fullmatch(r"[Pp]-?0*(\d+)", s)
                rows = d.execute("SELECT id,name,dob,sex,status FROM patients WHERE instr(lower(name),lower(?))>0 OR id=? "
                                 "ORDER BY id DESC LIMIT 100", (s, int(g.group(1)) if g else -1)).fetchall()
                return self.out(200, [dict(x) for x in rows])
            if p == "/api/patients" and m == "POST":
                need("register")
                c = clean(b)
                cur = d.execute("INSERT INTO patients(name,dob,sex,phone,address,kin,status,created) VALUES(?,?,?,?,?,?,?,?)",
                                (*c.values(), time.time()))
                log(d, un, "patient_registered", f"P-{cur.lastrowid:05d}", ip)
                return self.out(200, {"id": cur.lastrowid})
            g = re.fullmatch(r"/api/patients/(\d+)(/notes|/labs|/rx|/handoff)?", p)
            if g:
                need("pat")
                pid = int(g.group(1))
                pt = d.execute("SELECT * FROM patients WHERE id=?", (pid,)).fetchone()
                if not pt:
                    return self.err(404, "Patient not found.")
                if g.group(2) == "/notes" and m == "POST":
                    need("notes")
                    t = str(b.get("body", "")).strip()[:5000]
                    if not t:
                        raise Bad("Write a note before saving.")
                    d.execute("INSERT INTO notes(pid,uid,body,ts) VALUES(?,?,?,?)", (pid, u["id"], t, time.time()))
                    log(d, un, "note_added", f"P-{pid:05d}", ip)
                    return self.out(200, {})
                if g.group(2) == "/handoff" and m == "POST":
                    need("rxwrite")
                    st = handoff_state(d, pid)
                    if st and not st["open"] and st["locked"]:
                        raise Bad("This patient was already sent to pharmacy and billing. You can send them again after new lab results or a new appointment.")
                    if not (st and st["open"]):
                        d.execute("INSERT INTO handoffs(pid,by_id,ts) VALUES(?,?,?)", (pid, u["id"], time.time()))
                        log(d, un, "sent_to_pharmacy_billing", f"P-{pid:05d}", ip)
                    return self.out(200, {"ok": True})
                if g.group(2) == "/rx" and m == "POST":
                    need("rxwrite")
                    f = lambda k, n: str(b.get(k) or "").strip()[:n]
                    drug, dose, freq = f("drug", 100), f("dose", 60), f("freq", 60)
                    if not drug or not dose or not freq:
                        raise Bad("Enter the drug, the dose and how often to take it.")
                    rc = d.execute("INSERT INTO rx(pid,drug,dose,freq,duration,qty,instr,rx_by,created) VALUES(?,?,?,?,?,?,?,?,?)",
                                   (pid, drug, dose, freq, f("duration", 60), f("qty", 60), f("instr", 300), u["id"], time.time()))
                    charge(d, pid, u["id"], drug, "rx", rc.lastrowid)
                    log(d, un, "rx_written", f"P-{pid:05d}", ip)
                    return self.out(200, {})
                if g.group(2) == "/labs" and m == "POST":
                    need("laborder")
                    names = b.get("tests") if isinstance(b.get("tests"), list) else [b.get("test")]
                    names = [str(x or "").strip() for x in names]
                    if not names or len(names) > 30 or not all(names):
                        raise Bad("Choose at least one test.")
                    if r == "doctor":
                        fd = u["id"]
                    else:
                        ap = d.execute("SELECT doc FROM appts WHERE pid=? AND status!='Cancelled' ORDER BY slot DESC LIMIT 1", (pid,)).fetchone()
                        fd = ap["doc"] if ap else 0
                    done = []
                    for nm in names:
                        tr = d.execute("SELECT name FROM prices WHERE lower(name)=lower(?) AND category='lab' AND active=1", (nm,)).fetchone()
                        if not tr:
                            raise Bad("Choose tests from the facility's lab test list.")
                        if tr["name"] in done:
                            continue
                        done.append(tr["name"])
                        lb = d.execute("INSERT INTO labs(pid,test,ordered_by,ordered,for_doc) VALUES(?,?,?,?,?)", (pid, tr["name"], u["id"], time.time(), fd))
                        charge(d, pid, u["id"], tr["name"], "lab", lb.lastrowid)
                    log(d, un, "lab_ordered", f"P-{pid:05d}", ip)
                    return self.out(200, {"count": len(done)})
                if m == "PUT":
                    d.execute("UPDATE patients SET name=?,dob=?,sex=?,phone=?,address=?,kin=?,status=? WHERE id=?",
                              (*clean(b, pt["dob"]).values(), pid))
                    log(d, un, "patient_edited", f"P-{pid:05d}", ip)
                    return self.out(200, {"id": pid})
                if m == "GET":
                    out = dict(pt)
                    out.pop("allergies", None)
                    out["handoff"] = handoff_state(d, pid)
                    out["appts"] = [dict(x) for x in d.execute(
                        "SELECT a.id,a.slot,a.reason,a.status,u.name AS doc_name,v.sys,v.dia,v.pulse,v.weight,v.height,v.bmi,v.temp FROM appts a JOIN users u ON u.id=a.doc LEFT JOIN vitals v ON v.appt=a.id "
                        "WHERE a.pid=? ORDER BY a.slot DESC", (pid,))]
                    for x in out["appts"]:
                        x.update(vit_flags(x["sys"], x["dia"], x["temp"], age_of(pt["dob"])))
                    if r in PERM["labread"]:
                        out["labs"] = [dict(x) for x in d.execute(
                            "SELECT l.id,l.test,l.ordered,l.result,l.unit,l.ref,l.flag,l.comment,l.fields,l.not_done,l.done,l.cancelled,l.sent,o.name AS ordered_name "
                            "FROM labs l JOIN users o ON o.id=l.ordered_by WHERE l.pid=? ORDER BY l.id DESC", (pid,))]
                        for x in out["labs"]:
                            if not x["sent"]:
                                x.update(result=None, unit=None, ref=None, flag=None, comment=None, done=None, fields=None, rows=[], not_done=0)
                            else:
                                lab_decorate(x)
                        if r == "doctor":
                            d.execute("UPDATE labs SET dr_seen=1 WHERE pid=? AND (for_doc=? OR for_doc=0) AND sent=1", (pid, u["id"]))
                        out["rx"] = [dict(x) for x in d.execute(
                            "SELECT r.id,r.drug,r.dose,r.freq,r.duration,r.qty,r.instr,r.status,r.note,r.created,r.done,u.name AS doc_name "
                            "FROM rx r JOIN users u ON u.id=r.rx_by WHERE r.pid=? ORDER BY r.id DESC", (pid,))]
                    if r in PERM["notes"]:
                        out["notes"] = [dict(x) for x in d.execute(
                            "SELECT n.id,n.body,n.ts,u.name AS by_name,u.role AS by_role FROM notes n JOIN users u ON u.id=n.uid "
                            "WHERE n.pid=? ORDER BY n.id DESC", (pid,))]
                    log(d, un, "patient_viewed", f"P-{pid:05d}", ip)
                    return self.out(200, out)
            if p == "/api/doctors":
                need("pat")
                fee = d.execute("SELECT price FROM prices WHERE lower(name)=lower('Consultation') AND active=1").fetchone()
                out = [dict(x) for x in d.execute("SELECT id,name FROM users WHERE role='doctor' AND active=1 ORDER BY name")]
                for x in out:
                    x["consultation"] = fee["price"] if fee else 0
                return self.out(200, out)
            if p == "/api/appointments" and m == "GET":
                need("pat")
                day = q.get("date", [time.strftime("%Y-%m-%d")])[0]
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                    raise Bad("Enter a valid date.")
                rows = [dict(x) for x in d.execute(
                    "SELECT a.id,a.pid,a.doc AS doc_id,a.slot,a.reason,a.status,a.direct,p.name,p.dob,u.name AS doc_name,v.sys,v.dia,v.pulse,v.weight,v.height,v.bmi,v.temp FROM appts a "
                    "JOIN patients p ON p.id=a.pid JOIN users u ON u.id=a.doc LEFT JOIN vitals v ON v.appt=a.id WHERE substr(a.slot,1,10)=? OR a.direct=1 ORDER BY a.slot", (day,))]
                for x in rows:
                    x.update(vit_flags(x["sys"], x["dia"], x["temp"], age_of(x["dob"])))
                    st = handoff_state(d, x["pid"])
                    x["sent"], x["sent_open"] = bool(st and st["locked"]), bool(st and st["open"])
                    x["consultation_paid"] = service_paid(d, "appt", x["id"])
                return self.out(200, rows)
            if p == "/api/appointments" and m == "POST":
                need("pat")
                pid, doc = int(b.get("pid") or 0), int(b.get("doc") or 0)
                direct = bool(b.get("direct"))
                slot = str(b.get("slot", "")).strip()
                if direct:
                    slot = datetime.now().strftime("%Y-%m-%d %H:%M")
                else:
                    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", slot):
                        raise Bad("Choose a date and time.")
                    slot = slot.replace("T", " ")
                    if slot < client_now(b):
                        raise Bad("Appointments can only be booked for the current time or later. Choose a time that has not passed.")
                if not d.execute("SELECT 1 FROM patients WHERE id=?", (pid,)).fetchone():
                    raise Bad("Patient not found.")
                if not d.execute("SELECT 1 FROM users WHERE id=? AND role='doctor' AND active=1", (doc,)).fetchone():
                    raise Bad("Choose a doctor.")
                if d.execute("SELECT 1 FROM appts WHERE doc=? AND slot=? AND status='Scheduled'", (doc, slot)).fetchone():
                    raise Bad("That doctor already has an appointment at this time. Choose another time.")
                ap = d.execute("INSERT INTO appts(pid,doc,slot,reason,booked_by,created,direct) VALUES(?,?,?,?,?,?,?)",
                          (pid, doc, slot, str(b.get("reason", "")).strip()[:200], u["id"], time.time(), 1 if direct else 0))
                charge(d, pid, u["id"], "Consultation", "appt", ap.lastrowid)
                log(d, un, "appointment_booked", f"P-{pid:05d}", ip)
                return self.out(200, {})
            g = re.fullmatch(r"/api/appointments/(\d+)/vitals", p)
            if g and m == "POST":
                need("pat")
                ap = d.execute("SELECT a.pid,a.status,p.dob FROM appts a JOIN patients p ON p.id=a.pid WHERE a.id=?", (int(g.group(1)),)).fetchone()
                if not ap:
                    return self.err(404, "Appointment not found.")
                if ap["status"] == "Cancelled":
                    raise Bad("This appointment was cancelled, so vital signs cannot be recorded.")

                def val(k, lo, hi, label, whole):
                    v = b.get(k)
                    if v is None or str(v).strip() == "":
                        return None
                    try:
                        x = float(str(v).strip())
                    except ValueError:
                        raise Bad(f"{label} must be a number.")
                    if not lo <= x <= hi:
                        raise Bad(f"{label} must be between {lo} and {hi}.")
                    return int(round(x)) if whole else round(x, 1)
                sy, di = val("sys", 50, 300, "Blood pressure (top number)", True), val("dia", 30, 200, "Blood pressure (bottom number)", True)
                pu, wt, ht = val("pulse", 20, 250, "Pulse rate", True), val("weight", 0.5, 400, "Weight (kg)", False), val("height", 30, 250, "Height (cm)", False)
                tp = val("temp", 30, 44, "Body temperature (°C)", False)
                if (sy is None) != (di is None):
                    raise Bad("Enter both blood pressure numbers, the top and the bottom.")
                if sy is not None and di >= sy:
                    raise Bad("The top blood pressure number must be higher than the bottom one.")
                if all(x is None for x in (sy, pu, wt, ht, tp)):
                    raise Bad("Enter at least one reading.")
                bmi = round(wt / ((ht / 100) ** 2), 1) if wt and ht else None
                d.execute("INSERT OR REPLACE INTO vitals(appt,pid,sys,dia,pulse,weight,height,bmi,temp,by_id,ts) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          (int(g.group(1)), ap["pid"], sy, di, pu, wt, ht, bmi, tp, u["id"], time.time()))
                log(d, un, "vitals_recorded", f"P-{ap['pid']:05d}", ip)
                return self.out(200, {"bmi": bmi, **vit_flags(sy, di, tp, age_of(ap["dob"]))})
            g = re.fullmatch(r"/api/appointments/(\d+)/status", p)
            if g and m == "POST":
                need("pat")
                st = b.get("status")
                if st not in ("Scheduled", "Completed", "Cancelled", "No-show"):
                    raise Bad("Choose a valid status.")
                a = d.execute("SELECT pid,slot FROM appts WHERE id=?", (int(g.group(1)),)).fetchone()
                if not a:
                    return self.err(404, "Appointment not found.")
                if st == "Scheduled" and a["slot"] < client_now(b):
                    raise Bad("This appointment time has already passed. Book a new appointment instead.")
                d.execute("UPDATE appts SET status=? WHERE id=?", (st, int(g.group(1))))
                if st == "Cancelled":
                    uncharge(d, "appt", int(g.group(1)), un, ip)
                elif not d.execute("SELECT 1 FROM inv_items WHERE src='appt' AND ref=? AND voided=0", (int(g.group(1)),)).fetchone():
                    charge(d, a["pid"], u["id"], "Consultation", "appt", int(g.group(1)))
                log(d, un, "appointment_" + st.lower().replace("-", "_"), f"P-{a['pid']:05d}", ip)
                return self.out(200, {})
            if p == "/api/labs" and m == "GET":
                need("lab")
                dc = dept_cond("sono" if r == "sonographer" else "lab")
                data = {
                    "pending": [dict(x) for x in d.execute(
                        "SELECT l.id,l.test,l.ordered,l.seen,p.id AS pid,p.name,p.dob,p.sex,o.name AS ordered_name FROM labs l "
                        "JOIN patients p ON p.id=l.pid JOIN users o ON o.id=l.ordered_by WHERE l.result IS NULL AND l.cancelled=0 AND " + dc + " ORDER BY l.id")],
                    "drafts": [dict(x) for x in d.execute(
                        "SELECT l.id,l.test,l.ordered,l.result,l.unit,l.ref,l.flag,l.comment,l.fields,l.not_done,l.done,rb.name AS by_name,p.id AS pid,p.name,p.dob,p.sex,o.name AS ordered_name "
                        "FROM labs l JOIN patients p ON p.id=l.pid JOIN users o ON o.id=l.ordered_by LEFT JOIN users rb ON rb.id=l.done_by "
                        "WHERE l.result IS NOT NULL AND l.sent=0 AND l.cancelled=0 AND " + dc + " ORDER BY l.id")],
                    "done": [dict(x) for x in d.execute(
                        "SELECT l.id,l.test,l.result,l.unit,l.ref,l.flag,l.comment,l.fields,l.not_done,l.sent_ts AS done,rb.name AS by_name,p.id AS pid,p.name,p.dob,p.sex FROM labs l "
                        "JOIN patients p ON p.id=l.pid LEFT JOIN users rb ON rb.id=l.done_by WHERE l.sent=1 AND " + dc + " ORDER BY l.sent_ts DESC LIMIT 200")]}
                for key in ("pending", "drafts", "done"):
                    data[key] = [x for x in data[key] if service_paid(d, "lab", x["id"])]
                for x in data["pending"] + data["drafts"]:
                    lab_decorate(x, x["dob"], x["sex"], True)
                for x in data["done"]:
                    lab_decorate(x)
                return self.out(200, data)
            if p == "/api/labs/send" and m == "POST":
                need("lab")
                d.execute("BEGIN IMMEDIATE")
                sp = num(b.get("pid"), 1, 10 ** 9, "Choose a patient.")
                dq = dept_cond("sono" if r == "sonographer" else "lab", "test")
                left = d.execute("SELECT COUNT(*) FROM labs WHERE pid=? AND result IS NULL AND cancelled=0 AND " + dq, (sp,)).fetchone()[0]
                if left:
                    raise Bad(f"Enter the result of every test first. {left} still waiting.")
                n = d.execute("UPDATE labs SET sent=1, sent_ts=? WHERE pid=? AND result IS NOT NULL AND sent=0 AND cancelled=0 AND " + dq,
                              (time.time(), sp)).rowcount
                if not n:
                    raise Bad("There are no results to send.")
                log(d, un, "lab_results_sent", f"P-{sp:05d}", ip)
                return self.out(200, {"sent": n})
            if p == "/api/labs/seen" and m == "POST":
                need("lab")
                sp = num(b.get("pid"), 1, 10 ** 9, "Choose a patient.")
                d.execute("UPDATE labs SET seen=1 WHERE pid=? AND result IS NULL AND cancelled=0 AND " + dept_cond("sono" if r == "sonographer" else "lab", "test"), (sp,))
                log(d, un, "lab_patient_opened", f"P-{sp:05d}", ip)
                return self.out(200, {})
            g = re.fullmatch(r"/api/labs/(\d+)/cancel", p)
            if g and m == "POST":
                need("laborder")
                d.execute("BEGIN IMMEDIATE")
                row = d.execute("SELECT pid,result,cancelled FROM labs WHERE id=?", (int(g.group(1)),)).fetchone()
                if not row:
                    return self.err(404, "Test not found.")
                if row["cancelled"]:
                    raise Bad("This test is already cancelled.")
                if row["result"] is not None:
                    raise Bad("The lab has already done this test, so it can no longer be cancelled.")
                d.execute("UPDATE labs SET cancelled=1 WHERE id=?", (int(g.group(1)),))
                uncharge(d, "lab", int(g.group(1)), un, ip)
                log(d, un, "lab_cancelled", f"P-{row['pid']:05d}", ip)
                return self.out(200, {})
            g = re.fullmatch(r"/api/labs/(\d+)/(notdone|undo)", p)
            if g and m == "POST":
                need("lab")
                d.execute("BEGIN IMMEDIATE")
                lid, act = int(g.group(1)), g.group(2)
                row = d.execute("SELECT pid,test,not_done FROM labs WHERE id=? AND sent=0 AND cancelled=0", (lid,)).fetchone()
                if not row:
                    return self.err(404, "This test is not waiting for a result.")
                if (r == "sonographer") != (form_key(row["test"]) == "us"):
                    return self.err(403, "This test is reported by the sonographer." if form_key(row["test"]) == "us" else "This test is reported by the lab.")
                tag = f"P-{row['pid']:05d}"
                if act == "notdone":
                    why = str(b.get("reason") or "").strip()[:200] or ("The scan was not done" if form_key(row["test"]) == "us" else "The patient did not provide a sample")
                    d.execute("UPDATE labs SET result='Not done', unit='', ref='', flag='Not done', comment=?, fields=NULL, not_done=1, done_by=?, done=? WHERE id=?",
                              (why, u["id"], time.time(), lid))
                    ok, amt = uncharge(d, "lab", lid, un, ip, "Test not done")
                    log(d, un, "lab_not_done", tag, ip)
                    return self.out(200, {"removed": amt, "skipped": not ok})
                if not row["not_done"]:
                    raise Bad("This test is not marked NOT DONE.")
                d.execute("UPDATE labs SET result=NULL, unit=NULL, ref=NULL, flag=NULL, comment=NULL, fields=NULL, not_done=0, done_by=NULL, done=NULL WHERE id=?", (lid,))
                if not d.execute("SELECT 1 FROM inv_items WHERE src='lab' AND ref=? AND voided=0", (lid,)).fetchone():
                    charge(d, row["pid"], u["id"], row["test"], "lab", lid)
                log(d, un, "lab_not_done_undone", tag, ip)
                return self.out(200, {})
            g = re.fullmatch(r"/api/labs/(\d+)/result", p)
            if g and m == "POST":
                need("lab")
                row = d.execute("SELECT l.pid,l.test,l.not_done,p.dob,p.sex FROM labs l JOIN patients p ON p.id=l.pid WHERE l.id=? AND l.sent=0 AND l.cancelled=0",
                                (int(g.group(1)),)).fetchone()
                if not row:
                    return self.err(404, "This test is not waiting for a result.")
                if (r == "sonographer") != (form_key(row["test"]) == "us"):
                    return self.err(403, "This test is reported by the sonographer." if form_key(row["test"]) == "us" else "This test is reported by the lab.")
                res, unit, ref, flag, comment, fields = build_result(row["test"], b, row["dob"], row["sex"])
                d.execute("UPDATE labs SET result=?,unit=?,ref=?,flag=?,comment=?,fields=?,not_done=0,done_by=?,done=? WHERE id=?",
                          (res, unit, ref, flag, comment, json.dumps(fields, ensure_ascii=False) if fields else None, u["id"], time.time(), int(g.group(1))))
                if row["not_done"] and not d.execute("SELECT 1 FROM inv_items WHERE src='lab' AND ref=? AND voided=0", (int(g.group(1)),)).fetchone():
                    charge(d, row["pid"], u["id"], row["test"], "lab", int(g.group(1)))
                log(d, un, "lab_resulted", f"P-{row['pid']:05d}", ip)
                return self.out(200, {"flag": flag})
            if p == "/api/billing/patients" and m == "GET":
                need("bill")
                s = q.get("q", [""])[0].strip()[:50]
                if len(s) < 2:
                    return self.out(200, [])
                g = re.fullmatch(r"(?i)p-?0*(\d+)", s)
                return self.out(200, [dict(x) for x in d.execute(
                    "SELECT id,name FROM patients WHERE instr(lower(name),lower(?))>0 OR id=? ORDER BY name LIMIT 15",
                    (s, int(g.group(1)) if g else -1))])
            if p == "/api/results/waiting" and m == "GET":
                need("rxwrite")
                return self.out(200, [dict(x) for x in d.execute(
                    "SELECT p.id AS pid,p.name,COUNT(*) AS n,MAX(l.sent_ts) AS at FROM labs l JOIN patients p ON p.id=l.pid "
                    "WHERE (l.for_doc=? OR l.for_doc=0) AND l.sent=1 AND l.dr_seen=0 AND l.cancelled=0 GROUP BY p.id ORDER BY at", (u["id"],))])
            if p == "/api/drugs" and m == "GET":
                need("rxwrite")
                return self.out(200, [dict(x) for x in d.execute("SELECT id,name,price FROM prices WHERE active=1 AND COALESCE(category,'')='' ORDER BY name")])
            if p == "/api/labtests" and m == "GET":
                need("laborder")
                return self.out(200, [dict(x) for x in d.execute("SELECT id,name,price FROM prices WHERE category='lab' AND active=1 ORDER BY id")])
            if p == "/api/prices" and m == "GET":
                need("bill")
                rows = [dict(x) for x in d.execute("SELECT id,name,price,active,category FROM prices ORDER BY name")]
                for x in rows:
                    x["std"] = x["name"].lower() in LAB_NAMES
                return self.out(200, rows)
            if p == "/api/prices" and m == "POST":
                need("bill")
                nm = str(b.get("name", "")).strip()[:100]
                if not nm:
                    raise Bad("Enter the service name.")
                price = num(b.get("price"), 0, MAXAMT, "Enter the price as a whole number.")
                try:
                    d.execute("INSERT INTO prices(name,price,category) VALUES(?,?,?)", (nm, price, b.get("category") if b.get("category") in ("lab", "service") else ""))
                except sqlite3.IntegrityError:
                    raise Bad("That service is already on the price list.")
                log(d, un, "price_added", nm, ip)
                return self.out(200, {"updated": reprice_open(d, nm, price)})
            g = re.fullmatch(r"/api/prices/(\d+)/type", p)
            if g and m == "POST":
                need("bill")
                cat = b.get("category") or ""
                if cat not in ("", "service", "lab"):
                    raise Bad("Choose medicine, service or lab test.")
                row = d.execute("SELECT name FROM prices WHERE id=?", (int(g.group(1)),)).fetchone()
                if not row:
                    return self.err(404, "Item not found.")
                if row["name"].lower() in LAB_NAMES:
                    raise Bad("This is one of the facility's standard lab tests, so its type cannot be changed.")
                d.execute("UPDATE prices SET category=? WHERE id=?", (cat, int(g.group(1))))
                log(d, un, "price_type_changed", row["name"], ip)
                return self.out(200, {})
            g = re.fullmatch(r"/api/prices/(\d+)/edit", p)
            if g and m == "POST":
                need("bill")
                newp = num(b.get("price"), 0, MAXAMT, "Enter the price as a whole number.")
                d.execute("UPDATE prices SET price=? WHERE id=?", (newp, int(g.group(1))))
                log(d, un, "price_changed", g.group(1), ip)
                row = d.execute("SELECT name,active FROM prices WHERE id=?", (int(g.group(1)),)).fetchone()
                return self.out(200, {"updated": reprice_open(d, row["name"], newp) if row and row["active"] else 0})
            g = re.fullmatch(r"/api/prices/(\d+)/toggle", p)
            if g and m == "POST":
                need("bill")
                d.execute("UPDATE prices SET active=1-active WHERE id=?", (int(g.group(1)),))
                log(d, un, "price_toggled", g.group(1), ip)
                row = d.execute("SELECT name,price,active FROM prices WHERE id=?", (int(g.group(1)),)).fetchone()
                return self.out(200, {"updated": reprice_open(d, row["name"], row["price"]) if row and row["active"] else 0})
            if p == "/api/billing/summary" and m == "GET":
                need("bill")
                day = q.get("date", [time.strftime("%Y-%m-%d")])[0]
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                    raise Bad("Enter a valid date.")
                rows = [dict(x) for x in d.execute(
                    "SELECT pm.method, SUM(pm.amount) AS total, COUNT(*) AS n FROM payments pm JOIN invoices i ON i.id=pm.inv "
                    "WHERE i.void=0 AND date(pm.ts,'unixepoch','localtime')=? GROUP BY pm.method ORDER BY pm.method", (day,))]
                owed = d.execute(f"SELECT COALESCE(SUM({TOT}-{PAID}),0) FROM invoices i WHERE i.void=0").fetchone()[0]
                return self.out(200, {"by_method": rows, "total": sum(x["total"] for x in rows), "outstanding": owed})
            if p == "/api/unpaid-current" and m == "GET":
                need("pat")
                rows = d.execute(
                    f"SELECT p.id AS pid,p.name,i.id AS invoice_id,"
                    f"{TOT} AS total,{PAID} AS paid "
                    "FROM invoices i JOIN patients p ON p.id=i.pid "
                    "WHERE i.kind='visit' AND i.void=0 AND i.closed=0 "
                    "ORDER BY i.id DESC").fetchall()
                out = []
                for x in rows:
                    x = dict(x)
                    balance = x["total"] - x["paid"]
                    if balance > 0:
                        x["balance"] = balance
                        x["items"] = [r["descr"] for r in d.execute(
                            "SELECT descr FROM inv_items WHERE inv=? AND voided=0", (x["invoice_id"],))]
                        out.append(x)
                return self.out(200, out)
            if p == "/api/invoices" and m == "GET":
                need("bill")
                s = q.get("q", [""])[0].strip()[:50]
                gi, gp = re.fullmatch(r"(?i)inv-?0*(\d+)", s), re.fullmatch(r"(?i)p-?0*(\d+)", s)
                rows = d.execute(
                    f"SELECT i.id,i.pid,i.created,i.void,i.closed,p.name,{TOT} AS total,{PAID} AS paid,{UNP} AS unp FROM invoices i "
                    "JOIN patients p ON p.id=i.pid WHERE (instr(lower(p.name),lower(?))>0 OR i.id=? OR i.pid=?) "
                    "AND (i.kind!='visit' OR EXISTS(SELECT 1 FROM inv_items WHERE inv=i.id AND voided=0)) "
                    "ORDER BY i.id DESC LIMIT 500", (s, int(gi.group(1)) if gi else -1, int(gp.group(1)) if gp else -1)).fetchall()
                out = []
                for x in rows:
                    x = dict(x)
                    x["status"] = status(x["void"], x["total"], x["paid"], x["unp"])
                    if q.get("filter", ["all"])[0] == "unpaid" and x["status"] not in ("Unpaid", "Part paid", "Needs prices"):
                        continue
                    out.append(x)
                return self.out(200, out[:100])
            if p == "/api/invoices" and m == "POST":
                need("bill")
                pid = num(b.get("pid"), 1, 10 ** 9, "Choose a patient.")
                if not d.execute("SELECT 1 FROM patients WHERE id=?", (pid,)).fetchone():
                    raise Bad("Patient not found.")
                items = b.get("items")
                if not isinstance(items, list) or not 1 <= len(items) <= 30:
                    raise Bad("Add at least one service line.")
                lines = []
                for it in items:
                    if not isinstance(it, dict):
                        raise Bad("Bad service line.")
                    pr = list_price(d, it.get("desc"))
                    if not pr:
                        raise Bad("Every line must be an item from the Price list. Add it there first if it is not listed.")
                    if not same_price(it.get("price"), pr[1]):
                        raise Bad(PRICE_MSG)
                    lines.append((pr[0], num(it.get("qty"), 1, 1000, "Quantity must be a whole number from 1 to 1000."), pr[1]))
                if sum(x[1] * x[2] for x in lines) <= 0:
                    raise Bad("The invoice total must be more than zero.")
                cur = d.execute("INSERT INTO invoices(pid,created,created_by) VALUES(?,?,?)", (pid, time.time(), u["id"]))
                d.executemany("INSERT INTO inv_items(inv,descr,qty,price) VALUES(?,?,?,?)", [(cur.lastrowid, *x) for x in lines])
                log(d, un, "invoice_created", f"INV-{cur.lastrowid:05d}", ip)
                return self.out(200, {"id": cur.lastrowid})
            g = re.fullmatch(r"/api/invoices/(\d+)/(items|close)(?:/(\d+)/(edit|void|reprice))?", p)
            if g and m == "POST":
                need("bill")
                d.execute("BEGIN IMMEDIATE")
                iid = int(g.group(1))
                i = d.execute(f"SELECT i.*,{TOT} AS total,{PAID} AS paid,{UNP} AS unp FROM invoices i WHERE i.id=?", (iid,)).fetchone()
                if not i:
                    return self.err(404, "Invoice not found.")
                if i["void"] or i["closed"]:
                    raise Bad("This bill is closed. No more changes can be made.")
                tag = f"INV-{iid:05d}"
                if g.group(2) == "close":
                    if i["unp"]:
                        raise Bad("Set the price of every service first.")
                    if i["total"] - i["paid"] > 0:
                        raise Bad(f"The bill still has an unpaid balance of {i['total'] - i['paid']}.")
                    d.execute("UPDATE invoices SET closed=1 WHERE id=?", (iid,))
                    log(d, un, "bill_concluded", tag, ip)
                    finish_handoffs(d, i["pid"])
                    return self.out(200, {})
                if g.group(3) is None:
                    pr = list_price(d, b.get("desc"))
                    if not pr:
                        raise Bad("Choose an item from the Price list. Add it there first if it is not listed.")
                    if not same_price(b.get("price"), pr[1]):
                        raise Bad(PRICE_MSG)
                    d.execute("INSERT INTO inv_items(inv,descr,qty,price,src,priced) VALUES(?,?,?,?,'manual',1)",
                              (iid, pr[0], num(b.get("qty"), 1, 1000, "Quantity must be a whole number from 1 to 1000."), pr[1]))
                    log(d, un, "charge_added", tag, ip)
                    return self.out(200, {})
                it = d.execute("SELECT id,descr,price,priced FROM inv_items WHERE id=? AND inv=? AND voided=0", (int(g.group(3)), iid)).fetchone()
                if not it:
                    return self.err(404, "Charge not found.")
                if g.group(4) == "edit":
                    if not same_price(b.get("price"), it["price"]):
                        raise Bad(PRICE_MSG)
                    d.execute("UPDATE inv_items SET qty=? WHERE id=?", (num(b.get("qty"), 1, 1000, "Quantity must be a whole number from 1 to 1000."), it["id"]))
                elif g.group(4) == "reprice":
                    if it["priced"]:
                        raise Bad("This line already has its price.")
                    pr = list_price(d, it["descr"])
                    if not pr:
                        raise Bad("This item is not on the Price list, or it is hidden. Add or show it there first.")
                    d.execute("UPDATE inv_items SET price=?, priced=1 WHERE id=?", (pr[1], it["id"]))
                else:
                    why = str(b.get("reason", "")).strip()[:200]
                    if len(why) < 3:
                        raise Bad("Enter the reason for removing this charge.")
                    d.execute("UPDATE inv_items SET voided=1, void_reason=? WHERE id=?", (why, it["id"]))
                t = d.execute(f"SELECT {TOT} AS total, {PAID} AS paid FROM invoices i WHERE i.id=?", (iid,)).fetchone()
                if t["paid"] > t["total"]:
                    raise Bad("Payments already exceed the new total. Refunds are not supported yet.")
                log(d, un, {"edit": "charge_quantity_changed", "reprice": "charge_repriced"}.get(g.group(4), "charge_removed"), tag, ip)
                return self.out(200, {})
            g = re.fullmatch(r"/api/invoices/(\d+)(/pay|/void)?", p)
            if g:
                need("bill")
                iid = int(g.group(1))
                if m == "POST":
                    d.execute("BEGIN IMMEDIATE")
                i = d.execute(f"SELECT i.*,p.name AS patient_name,u.name AS by_name,{TOT} AS total,{PAID} AS paid FROM invoices i "
                              "JOIN patients p ON p.id=i.pid JOIN users u ON u.id=i.created_by WHERE i.id=?", (iid,)).fetchone()
                if not i:
                    return self.err(404, "Invoice not found.")
                if m == "POST" and g.group(2) == "/pay":
                    if i["void"]:
                        raise Bad("This invoice is void.")
                    if i["closed"]:
                        raise Bad("This bill is already concluded.")
                    if d.execute("SELECT COUNT(*) FROM inv_items WHERE inv=? AND voided=0 AND priced=0", (iid,)).fetchone()[0]:
                        raise Bad("Set the price of every service marked 'Price needed' before taking payment.")
                    amt = num(b.get("amount"), 1, MAXAMT, "Enter the amount received as a whole number.")
                    if b.get("method") not in METHODS:
                        raise Bad("Choose how the patient paid.")
                    bal = i["total"] - i["paid"]
                    if amt > bal:
                        raise Bad(f"The amount is more than the balance of {bal}.")
                    d.execute("INSERT INTO payments(inv,amount,method,ref,ts,received_by) VALUES(?,?,?,?,?,?)",
                              (iid, amt, b["method"], str(b.get("ref", "")).strip()[:60], time.time(), u["id"]))
                    log(d, un, "payment_received", f"INV-{iid:05d}", ip)
                    return self.out(200, {})
                if m == "POST" and g.group(2) == "/void":
                    if i["void"]:
                        raise Bad("This invoice is already void.")
                    if i["paid"] > 0:
                        raise Bad("An invoice that has payments cannot be voided.")
                    why = str(b.get("reason", "")).strip()[:200]
                    if len(why) < 3:
                        raise Bad("Enter the reason for voiding this invoice.")
                    d.execute("UPDATE invoices SET void=1, void_reason=? WHERE id=?", (why, iid))
                    log(d, un, "invoice_voided", f"INV-{iid:05d}", ip)
                    return self.out(200, {})
                if m == "GET" and not g.group(2):
                    log(d, un, "invoice_viewed", f"INV-{iid:05d}", ip)
                    return self.out(200, inv_detail(d, iid))
            if p == "/api/handoffs" and m == "GET":
                need("hand")
                return self.out(200, handoff_list(d))
            if p == "/api/handoffs/new" and m == "GET":
                need("hand")
                return self.out(200, [dict(x) for x in d.execute(
                    "SELECT p.id AS pid,p.name,MAX(h.ts) AS at FROM handoffs h JOIN patients p ON p.id=h.pid "
                    "WHERE h.done=0 AND h.seen=0 GROUP BY p.id ORDER BY at")])
            if p == "/api/handoffs/seen" and m == "POST":
                need("hand")
                d.execute("UPDATE handoffs SET seen=1 WHERE done=0 AND seen=0")
                log(d, un, "handoff_alert_acknowledged", "", ip)
                return self.out(200, {})
            g = re.fullmatch(r"/api/handoffs/(\d+)/finish", p)
            if g and m == "POST":
                need("handfin")
                d.execute("BEGIN IMMEDIATE")
                h = d.execute("SELECT * FROM handoffs WHERE id=? AND done=0", (int(g.group(1)),)).fetchone()
                if not h:
                    return self.err(404, "This patient is no longer waiting.")
                if d.execute("SELECT COUNT(*) FROM rx WHERE pid=? AND status='Active'", (h["pid"],)).fetchone()[0]:
                    raise Bad("Medicine is still waiting to be dispensed for this patient.")
                iv = d.execute(f"SELECT i.id,{TOT} AS total,{PAID} AS paid,{UNP} AS unp FROM invoices i WHERE i.pid=? "
                               "AND i.kind='visit' AND i.closed=0 AND i.void=0 ORDER BY i.id DESC LIMIT 1", (h["pid"],)).fetchone()
                if iv:
                    if iv["unp"]:
                        raise Bad("Set the price of every service on the bill first.")
                    if iv["total"] - iv["paid"] > 0:
                        raise Bad(f"The bill still has an unpaid balance of {iv['total'] - iv['paid']}.")
                    d.execute("UPDATE invoices SET closed=1 WHERE id=?", (iv["id"],))
                    log(d, un, "bill_concluded", f"INV-{iv['id']:05d}", ip)
                finish_handoffs(d, h["pid"])
                log(d, un, "visit_finished", f"P-{h['pid']:05d}", ip)
                return self.out(200, {})
            if p == "/api/pharmacy/new" and m == "GET":
                need("pharm")
                return self.out(200, [dict(x) for x in d.execute(
                    "SELECT p.id AS pid,p.name,COUNT(*) AS n,MAX(r.created) AS at FROM rx r JOIN patients p ON p.id=r.pid "
                    "WHERE r.status='Active' AND r.seen=0 GROUP BY p.id ORDER BY at")])
            if p == "/api/rx/seen" and m == "POST":
                need("pharm")
                d.execute("UPDATE rx SET seen=1 WHERE status='Active' AND seen=0")
                log(d, un, "pharmacy_alert_acknowledged", "", ip)
                return self.out(200, {})
            if p == "/api/pharmacy" and m == "GET":
                need("pharm")
                base = ("SELECT r.id,r.pid,r.drug,r.dose,r.freq,r.duration,r.qty,r.instr,r.status,r.note,r.created,r.done,r.seen,"
                        "p.name,p.dob,p.sex,u.name AS doc_name FROM rx r JOIN patients p ON p.id=r.pid "
                        "JOIN users u ON u.id=r.rx_by ")
                pend = [dict(x) for x in d.execute(base + "WHERE r.status='Active' ORDER BY r.id")]
                bills = {}
                hf = handoff_list(d)
                for pp in {x["pid"] for x in pend} | {x["pid"] for x in hf}:
                    vb = d.execute("SELECT id FROM invoices WHERE pid=? AND kind='visit' AND closed=0 AND void=0 ORDER BY id DESC LIMIT 1", (pp,)).fetchone()
                    if vb:
                        bills[pp] = inv_detail(d, vb["id"])
                return self.out(200, {
                    "pending": pend, "bills": bills, "handoffs": hf,
                    "done": [dict(x) for x in d.execute(base + "WHERE r.status IN ('Dispensed','Rejected') ORDER BY r.done DESC LIMIT 50")]})
            g = re.fullmatch(r"/api/rx/(\d+)/(dispense|reject|cancel)", p)
            if g and m == "POST":
                act = g.group(2)
                need("rxwrite" if act == "cancel" else "pharm")
                d.execute("BEGIN IMMEDIATE")
                row = d.execute("SELECT pid,status FROM rx WHERE id=?", (int(g.group(1)),)).fetchone()
                if not row:
                    return self.err(404, "Prescription not found.")
                if row["status"] != "Active":
                    raise Bad("This prescription is no longer active.")
                why = str(b.get("note", "")).strip()[:200]
                if act != "dispense" and len(why) < 3:
                    raise Bad("Enter the reason.")
                st = {"dispense": "Dispensed", "reject": "Rejected", "cancel": "Cancelled"}[act]
                iv, owing, credit = None, False, False
                if act == "dispense":
                    iv = d.execute(f"SELECT i.id,{TOT} AS total,{PAID} AS paid,{UNP} AS unp FROM invoices i WHERE i.pid=? "
                                   "AND i.kind='visit' AND i.closed=0 AND i.void=0 ORDER BY i.id DESC LIMIT 1", (row["pid"],)).fetchone()
                    owing = bool(iv and (iv["unp"] or iv["total"] - iv["paid"] > 0))
                    if owing:
                        if not b.get("credit"):
                            raise Bad("The bill is not settled. Take payment (and set any missing prices) before dispensing.")
                        if r not in PERM["bill"]:
                            raise Bad("Only pharmacy-and-billing staff can dispense on credit. Send the patient to the cashier.")
                        if len(why) < 3:
                            raise Bad("Enter the reason for dispensing on credit.")
                        credit = True
                d.execute("UPDATE rx SET status=?, note=?, done_by=?, done=? WHERE id=?", (st, why, u["id"], time.time(), int(g.group(1))))
                if st in ("Rejected", "Cancelled"):
                    uncharge(d, "rx", int(g.group(1)), un, ip)
                log(d, un, "rx_dispensed_on_credit" if credit else "rx_" + st.lower(), f"P-{row['pid']:05d}", ip)
                if act == "dispense" and iv and not owing:
                    if d.execute("SELECT COUNT(*) FROM rx WHERE pid=? AND status='Active'", (row["pid"],)).fetchone()[0] == 0:
                        d.execute("UPDATE invoices SET closed=1 WHERE id=?", (iv["id"],))
                        log(d, un, "bill_concluded", f"INV-{iv['id']:05d}", ip)
                        finish_handoffs(d, row["pid"])
                return self.out(200, {})
            if p == "/api/reports" and m == "GET":
                need("reports")
                kind = q.get("period", ["month"])[0]
                if kind not in ("week", "month", "quarter", "year"):
                    raise Bad("Choose weekly, monthly, quarterly or yearly.")
                try:
                    d0 = date.fromisoformat(q.get("date", [""])[0])
                except ValueError:
                    d0 = date.today()
                try:
                    tzo = int(q.get("tzo", [""])[0])
                    if abs(tzo) > 14 * 60:
                        raise ValueError
                except ValueError:
                    tzo = -int(datetime.now().astimezone().utcoffset().total_seconds() // 60)
                a, z = p_range(kind, d0)
                b0, b1 = ep_bounds(a, z, tzo)
                if r == "management":
                    log(d, un, "report_viewed", f"{kind} {a.isoformat()}", ip)
                return self.out(200, report_full(d, kind, a, z, b0, b1, tzo))
            if p.startswith("/api/users") or p == "/api/audit":
                need("admin")
                if p == "/api/audit":
                    return self.out(200, [dict(x) for x in d.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 300")])
                if p == "/api/users" and m == "GET":
                    return self.out(200, [dict(x) for x in d.execute("SELECT id,username,name,role,active FROM users ORDER BY id")])
                if p == "/api/users" and m == "POST":
                    nu, nm, rl = str(b.get("username", "")).strip().lower(), str(b.get("name", "")).strip()[:100], b.get("role")
                    password = str(b.get("password", ""))
                    if not re.fullmatch(r"[a-z0-9._-]{3,30}", nu) or not nm or rl not in ROLES:
                        raise Bad("Enter a username (3-30 letters or digits), a full name and a role.")
                    if not password:
                        raise Bad("Enter a password.")
                    if d.execute("SELECT 1 FROM users WHERE username=?", (nu,)).fetchone():
                        raise Bad("That username is taken.")
                    d.execute("INSERT INTO users(username,name,role,pw,must_change) VALUES(?,?,?,?,0)", (nu, nm, rl, hpw(password)))
                    log(d, un, "user_created", nu, ip)
                    return self.out(200, {})
                g = re.fullmatch(r"/api/users/(\d+)/(toggle|reset|role|edit|delete)", p)
                if g and m == "POST":
                    uid, act = int(g.group(1)), g.group(2)
                    tu = d.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
                    if not tu:
                        return self.err(404, "User not found.")
                    if act == "edit":
                        nu = str(b.get("username", "")).strip().lower()
                        nm = str(b.get("name", "")).strip()[:100]
                        rl = b.get("role")
                        if not re.fullmatch(r"[a-z0-9._-]{3,30}", nu) or not nm or rl not in ROLES:
                            raise Bad("Enter a valid username, full name and role.")
                        if d.execute("SELECT 1 FROM users WHERE lower(username)=? AND id<>?", (nu, uid)).fetchone():
                            raise Bad("That username is taken.")
                        d.execute("UPDATE users SET username=?, name=?, role=? WHERE id=?", (nu, nm, rl, uid))
                        d.execute("DELETE FROM sessions WHERE uid=?", (uid,))
                        log(d, un, "user_edited", tu["username"], ip)
                        return self.out(200, {})
                    if act == "delete":
                        if uid == u["id"]:
                            raise Bad("You cannot delete your own account.")
                        d.execute("DELETE FROM sessions WHERE uid=?", (uid,))
                        try:
                            d.execute("DELETE FROM users WHERE id=?", (uid,))
                        except sqlite3.IntegrityError:
                            raise Bad("Cannot delete this account because it has notes or appointments. Deactivate it instead.")
                        d.commit()
                        log(d, un, "user_deleted", tu["username"], ip)
                        return self.out(200, {})
                    if act == "role":
                        if uid == u["id"]:
                            raise Bad("You cannot change your own role.")
                        if b.get("role") not in ROLES:
                            raise Bad("Choose a valid role.")
                        d.execute("UPDATE users SET role=? WHERE id=?", (b["role"], uid))
                        d.execute("DELETE FROM sessions WHERE uid=?", (uid,))
                        log(d, un, "role_changed", tu["username"] + " to " + b["role"], ip)
                        return self.out(200, {})
                    if act == "toggle":
                        if uid == u["id"]:
                            raise Bad("You cannot deactivate your own account.")
                        d.execute("UPDATE users SET active=1-active WHERE id=?", (uid,))
                        d.execute("DELETE FROM sessions WHERE uid=?", (uid,))
                        log(d, un, "user_toggled", tu["username"], ip)
                        return self.out(200, {})
                    t = secrets.token_urlsafe(9)
                    d.execute("UPDATE users SET pw=?, must_change=1 WHERE id=?", (hpw(t), uid))
                    d.execute("DELETE FROM sessions WHERE uid=?", (uid,))
                    log(d, un, "password_reset", tu["username"], ip)
                    return self.out(200, {"temp": t})
        self.err(404, "Not found")


if __name__ == "__main__":
    init()
    with db() as d:
        if not d.execute("SELECT 1 FROM users").fetchone():
            pw = secrets.token_urlsafe(9)
            d.execute("INSERT INTO users(username,name,role,pw) VALUES('admin','Administrator','admin',?)", (hpw(pw),))
            print(f"\nFIRST RUN: sign in as 'admin' with password: {pw}\nYou will be asked to change it.\n")
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"Running on http://{host}:{PORT}  (Ctrl+C to stop)")
    ThreadingHTTPServer((host, PORT), H).serve_forever()

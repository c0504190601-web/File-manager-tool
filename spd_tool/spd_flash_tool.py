#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SPD Flash Tool - ממשק לשאיבה (read_flash) וצריבה (write) של טלפון UMS9117 (פרו 30)
עוטף את spd_dump (הכלי הישן או spd_dump_it של TomKing062).

הרצה:   python spd_flash_tool.py
לבדיקה בלי חומרה: סמן "הרצה יבשה" - התוכנה רק מדפיסה את הפקודה.
"""
import os
import sys
import json
import re
import time
import queue
import hashlib
import threading
import subprocess
import datetime

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox, simpledialog
    HAVE_TK = True
except Exception:  # מאפשר לייבא את הלוגיקה גם בלי תצוגה (בדיקות)
    tk = None
    HAVE_TK = False

# ב-EXE (PyInstaller) הקובץ רץ מתיקיית זמנית, לכן ההגדרות נשמרות ליד ה-EXE עצמו
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "spd_tool_config.json")

# כלל הברזל מהמסמך: פקודות שהתוכנה לעולם לא תריץ
FORBIDDEN_RE = re.compile(r"erase|repartition|w_force|efuse|secure", re.I)

WRITE_TEMPLATES = {
    "write_flash  (קובץ, כתובת)": ["write_flash", "{file}", "{addr}"],
    "write_part  (שם חלק, קובץ)": ["write_part", "{name}", "{file}"],
}

DEFAULT_CONFIG = {
    "tool": r"C:\spd2\spd_dump.exe",
    "extra_args": "",
    "fdl1": r"C:\spd2\nokia\fdl1.bin",
    "fdl1_addr": "0x6200",
    "fdl2": r"C:\spd2\nokia\fdl2.bin",
    "fdl2_addr": "0x80100000",
    "blk_size": "0x1000",
    "wait": "300",
    "keep_charge": True,
    "backup_root": os.path.join(os.path.expanduser("~"), "spd_backups"),
    "dry_run": False,
    "verify": True,
    "write_mode": list(WRITE_TEMPLATES.keys())[0],
    "partitions": [
        {"name": "user", "addr": "0x80000004", "size": "", "protected": False, "backup": ""},
        {"name": "mmi_res", "addr": "0x90000004", "size": "0x1700000", "protected": False, "backup": ""},
        {"name": "nv", "addr": "", "size": "", "protected": True, "backup": ""},
    ],
}


# ----------------------------------------------------------------- עזרים
def parse_int(s):
    s = str(s).strip()
    return int(s, 0) if s else None


def sha1_file(path, chunk=1 << 20):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def check_forbidden(args):
    """מחזיר את הארגומנט האסור הראשון (או None). נתיבי קבצים לא נבדקים."""
    for a in args:
        if os.sep in a or "/" in a or "\\" in a:
            continue
        if FORBIDDEN_RE.search(a):
            return a
    return None


def quote_cmd(args):
    return " ".join('"%s"' % a if (" " in a) else a for a in args)


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ----------------------------------------------------------------- מנוע (בלי ממשק)
class Engine:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.proc = None
        self.stopped = False

    # --- בניית פקודות
    def prefix(self):
        c = self.cfg
        args = [c["tool"]]
        args += c["extra_args"].split()
        args += ["--wait", str(c["wait"])]
        if c["keep_charge"]:
            args += ["keep_charge", "1"]
        args += ["fdl", c["fdl1"], c["fdl1_addr"]]
        if str(c["blk_size"]).strip():
            args += ["blk_size", c["blk_size"]]
        args += ["fdl", c["fdl2"], c["fdl2_addr"]]
        return args

    @staticmethod
    def read_cmd(part, outpath, size=None):
        size = size if size is not None else parse_int(part["size"])
        return ["read_flash", part["addr"], "0", hex(size), outpath]

    def write_cmd(self, part, filepath):
        tpl = WRITE_TEMPLATES[self.cfg["write_mode"]]
        return [t.format(file=filepath, addr=part["addr"], name=part["name"]) for t in tpl]

    # --- הרצה
    def stop(self):
        self.stopped = True
        p = self.proc
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

    def run(self, args, dry):
        bad = check_forbidden(args)
        if bad:
            self.log("נחסם: הפקודה '%s' אסורה (כלל ברזל)." % bad, "err")
            return None
        self.log("$ " + quote_cmd(args), "cmd")
        if dry:
            self.log("(הרצה יבשה - לא הורץ דבר)", "info")
            return 0
        tool = args[0]
        if not os.path.isfile(tool):
            self.log("כלי spd_dump לא נמצא בנתיב: %s" % tool, "err")
            return None
        self.stopped = False
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        try:
            self.proc = subprocess.Popen(
                args, cwd=os.path.dirname(os.path.abspath(tool)),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, **kw)
        except Exception as e:
            self.log("כשל בהפעלת הכלי: %s" % e, "err")
            return None
        buf = b""
        fd = self.proc.stdout
        while True:
            chunk = os.read(fd.fileno(), 4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]+", buf)
            buf = parts.pop()
            for ln in parts:
                self._emit(ln)
        if buf:
            self._emit(buf)
        code = self.proc.wait()
        self.log("הכלי הסתיים (קוד %s)%s" % (code, " - נעצר ידנית" if self.stopped else ""), "info")
        return code

    def _emit(self, raw):
        t = raw.decode("utf-8", "replace").strip()
        if not t:
            return
        bad = re.search(r"fail|error|timeout|incompatible|unable|not exist", t, re.I)
        self.log(t, "err" if bad else "out")

    # --- משימות
    def job_read(self, parts, outdir):
        dry = self.cfg["dry_run"]
        todo = []
        for p in parts:
            if not p["addr"]:
                self.log("דילוג על %s: חסרה כתובת." % p["name"], "err")
            elif parse_int(p["size"]) is None:
                self.log("דילוג על %s: חסר גודל (auto לא עובד בחלק הזה, ראה ייבוא גדלים)." % p["name"], "err")
            else:
                todo.append(p)
        if not todo:
            self.log("אין מה לשאוב.", "err")
            return {}
        os.makedirs(outdir, exist_ok=True)
        args = self.prefix()
        outs = {}
        for p in todo:
            out = os.path.join(outdir, p["name"] + ".bin")
            outs[p["name"]] = out
            args += self.read_cmd(p, out)
        code = self.run(args, dry)
        results = {}
        if dry or code is None:
            return results
        for p in todo:
            out, want = outs[p["name"]], parse_int(p["size"])
            if os.path.isfile(out) and os.path.getsize(out) == want:
                self.log("✔ %s נשאב: %d בייט, sha1=%s" % (p["name"], want, sha1_file(out)), "ok")
                results[p["name"]] = out
            else:
                got = os.path.getsize(out) if os.path.isfile(out) else 0
                self.log("✘ %s נכשל (נשאבו %d מתוך %d)" % (p["name"], got, want), "err")
        return results

    def job_write(self, part, filepath, verify_dir):
        dry = self.cfg["dry_run"]
        if part.get("protected"):
            self.log("החלק %s מוגן - אין כתיבה אליו." % part["name"], "err")
            return False
        if not part["addr"]:
            self.log("חסרה כתובת.", "err")
            return False
        fsize = os.path.getsize(filepath)
        psize = parse_int(part["size"])
        if fsize == 0:
            self.log("הקובץ ריק.", "err")
            return False
        if psize is not None and fsize > psize:
            self.log("הקובץ (%d) גדול מהחלק (%d) - נחסם." % (fsize, psize), "err")
            return False
        bk = part.get("backup", "")
        if not bk or not os.path.isfile(bk):
            self.log("אין גיבוי רשום של %s - קודם שאב אותו (או ייבא מתיקיית גיבוי)." % part["name"], "err")
            return False
        args = self.prefix() + self.write_cmd(part, filepath)
        vpath = None
        if self.cfg["verify"]:
            os.makedirs(verify_dir, exist_ok=True)
            vpath = os.path.join(verify_dir, part["name"] + "_verify.bin")
            if os.path.isfile(vpath):
                os.remove(vpath)
            args += self.read_cmd(part, vpath, size=fsize)
        code = self.run(args, dry)
        if dry or code is None:
            return False
        if vpath:
            if os.path.isfile(vpath) and os.path.getsize(vpath) == fsize:
                a, b = sha1_file(filepath), sha1_file(vpath)
                if a == b:
                    self.log("✔ הכתיבה אומתה (קריאה חוזרת זהה, sha1=%s)" % a, "ok")
                    return True
                self.log("✘ הקריאה החוזרת שונה מהקובץ שנכתב!", "err")
            else:
                self.log("לא ניתן לאמת - הקריאה החוזרת לא הושלמה (ייתכן שהכתיבה לא בוצעה).", "err")
            return False
        self.log("הכלי הסתיים. לא בוצע אימות (כבוי).", "info")
        return True

    def job_print(self):
        return self.run(self.prefix() + ["print"], self.cfg["dry_run"])


# ----------------------------------------------------------------- ממשק
HELP_TEXT = [
    ("h", "איך נכנסים למצב הורדה"),
    ("p", "1. מכבים את הטלפון ומוציאים את הסוללה.\n"
          "2. מחזירים את הסוללה.\n"
          "3. מחזיקים לחוץ את מקש ה-boot.\n"
          "4. מחברים כבל USB למחשב (בזמן שהמקש לחוץ).\n"
          "חשוב: קודם לוחצים \"התחל\" בתוכנה, ורק אחר כך מחברים את הטלפון. התוכנה ממתינה לחיבור עד 300 שניות (אפשר לשנות בהגדרות)."),
    ("h", "לשונית שאיבה (גיבוי)"),
    ("p", "שאיבה = קריאה של חלקים מהזיכרון של הטלפון לקבצים במחשב. היא לא משנה כלום בטלפון.\n"
          "• מסמנים את החלקים הרצויים ולוחצים \"התחל שאיבה\".\n"
          "• כל החלקים שסומנו נשאבים בחיבור אחד, כך שלא צריך להוציא סוללה בין חלק לחלק.\n"
          "• הקבצים נשמרים בתיקייה עם תאריך ושעה, ובסוף התוכנה בודקת שהגודל נכון ומציגה sha1.\n"
          "• כדי לשאוב חלק חייבים לדעת את הגודל שלו (\"auto\" לא עובד בחלק הזה). אם יש לך גיבוי ישן, הכפתור \"ייבא גדלים מגיבוי קיים\" ימלא את הגדלים לבד מגודל הקבצים."),
    ("h", "לשונית צריבה"),
    ("p", "צריבה = כתיבה של קובץ לתוך חלק בטלפון. זו פעולה מסוכנת - קלקול של חלק קריטי עלול למנוע מהטלפון לעלות.\n"
          "• בוחרים חלק, בוחרים קובץ, ולוחצים \"התחל צריבה\".\n"
          "• התוכנה לא תאפשר צריבה לחלק שאין ממנו גיבוי רשום (קודם שואבים אותו או מייבאים גיבוי).\n"
          "• לא ניתן לצרוב קובץ שגדול מהחלק, ולא לחלקים מוגנים (כמו nv עם ה-IMEI).\n"
          "• אחרי הצריבה, אם \"אמת אחרי כתיבה\" מסומן, התוכנה קוראת את החלק חזרה ומשווה לקובץ שנכתב.\n"
          "• צריבה ל-user מבקשת להקליד את שם החלק לאישור, כי קלקול שלו מונע אתחול."),
    ("h", "החלקים הידועים"),
    ("p", "• user - קוד המערכת והתפריט (כתובת 0x80000004). מסוכן.\n"
          "• mmi_res - תמונות וצלילים (כתובת 0x90000004, גודל 0x1700000). החלק הכי בטוח לניסויים.\n"
          "• nv - כולל את ה-IMEI. מוגן, לא כותבים אליו. כדי לשאוב אותו צריך להזין כתובת וגודל.\n"
          "אפשר להוסיף חלקים נוספים דרך \"עריכת רשימת חלקים\" או להציג את טבלת החלקים של הטלפון בהגדרות."),
    ("h", "פקודות שהתוכנה לעולם לא מריצה"),
    ("p", "erase_all, erase_part, erase_flash, repartition, erase_nv, erase_runnv, erase_usernv, w_force, eFUSE, secure. הן נחסמות גם אם יוכנסו ידנית בארגומנטים הנוספים."),
    ("h", "תוכנית ניסוי ראשונה (מומלץ)"),
    ("p", "1. שואבים את mmi_res.\n"
          "2. בלשונית צריבה בוחרים mmi_res ואת אותו הקובץ שנשאב, בדיוק, וצורבים בחזרה עם אימות. כך מוכיחים שהכתיבה עובדת בלי לשנות תוכן.\n"
          "3. רק אם זה הצליח, ממשיכים לעריכה אמיתית."),
    ("h", "אם משהו נכשל"),
    ("p", "• \"usb_recv failed: LIBUSB_ERROR_TIMEOUT\" בשליחת FDL2 - הכלי החדש לא מצליח לטעון FDL2 על הטלפון הזה. בהגדרות אפשר להחליף לכלי הישן, או לנסות t117_fdl1.bin כקובץ FDL1.\n"
          "• הצריבה נכשלת עם שיטה אחת - בהגדרות מחליפים את \"שיטת כתיבה\" (write_flash / write_part). שתי השיטות לא נבדקו עדיין מול הטלפון.\n"
          "• \"File does not exist\" - התוכנה שולחת נתיבים מלאים, ולכן בדרך כלל זו טעות בנתיב של FDL או של הכלי בהגדרות.\n"
          "• מצב בדיקה (בהגדרות) מציג את הפקודה בלי להריץ אותה."),
]

if HAVE_TK:
    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title("שאיבה וצריבה - טלפון UMS9117 (פרו 30)")
            self.geometry("880x760")
            self.cfg = load_config()
            self.q = queue.Queue()
            self.engine = Engine(self.cfg, lambda m, t="out": self.q.put((m, t)))
            self.busy = False
            self.sel_vars = {}
            st = ttk.Style(self)
            st.configure("Big.TButton", font=("Segoe UI", 12, "bold"), padding=8)
            self._build()
            self._rebuild_parts()
            self.after(100, self._poll)
            self.protocol("WM_DELETE_WINDOW", self._close)

        # ---------------- בנייה
        def _build(self):
            top = ttk.Frame(self)
            top.pack(fill="x", padx=10, pady=(8, 0))
            ttk.Button(top, text="⚙ הגדרות", command=self._settings).pack(side="left")
            ttk.Label(top, text="שאיבה וצריבה - UMS9117 (פרו 30)",
                      font=("Segoe UI", 13, "bold")).pack(side="right")

            bottom = ttk.Frame(self)
            bottom.pack(side="bottom", fill="both", padx=10, pady=(0, 8))
            pr = ttk.Frame(bottom)
            pr.pack(fill="x")
            self.stop_btn = ttk.Button(pr, text="עצור", command=self.engine.stop, state="disabled")
            self.stop_btn.pack(side="left")
            self.pb = ttk.Progressbar(pr, mode="indeterminate")
            self.pb.pack(side="left", fill="x", expand=True, padx=8)
            lf = ttk.Frame(bottom)
            lf.pack(fill="both", expand=True, pady=(4, 0))
            self.logbox = tk.Text(lf, height=11, bg="#111", fg="#ddd", font=("Consolas", 10), wrap="word")
            sb = ttk.Scrollbar(lf, command=self.logbox.yview)
            self.logbox.configure(yscrollcommand=sb.set)
            sb.pack(side="right", fill="y")
            self.logbox.pack(fill="both", expand=True)
            for tag, col in [("err", "#ff6b6b"), ("ok", "#69db7c"), ("cmd", "#74c0fc"),
                             ("info", "#ffd43b"), ("out", "#ddd")]:
                self.logbox.tag_configure(tag, foreground=col)

            self.nb = ttk.Notebook(self)
            self.nb.pack(fill="both", expand=True, padx=10, pady=8)
            self.tab_read = ttk.Frame(self.nb)
            self.tab_write = ttk.Frame(self.nb)
            self.tab_help = ttk.Frame(self.nb)
            self.nb.add(self.tab_read, text="   שאיבה   ")
            self.nb.add(self.tab_write, text="   צריבה   ")
            self.nb.add(self.tab_help, text="   הסברים   ")
            self._build_read()
            self._build_write()
            self._build_help()

        def _build_read(self):
            f = self.tab_read
            ttk.Label(f, text="סמן את החלקים לשאיבה ולחץ \"התחל שאיבה\". השאיבה לא משנה כלום בטלפון.").pack(
                anchor="e", padx=12, pady=(10, 4))
            self.parts_frame = ttk.Frame(f)
            self.parts_frame.pack(fill="x", padx=24)
            row = ttk.Frame(f)
            row.pack(fill="x", padx=12, pady=6)
            ttk.Button(row, text="סמן הכל", command=lambda: self._select_all(True)).pack(side="right", padx=3)
            ttk.Button(row, text="נקה סימון", command=lambda: self._select_all(False)).pack(side="right", padx=3)
            ttk.Button(row, text="ייבא גדלים מגיבוי קיים…", command=self._import_sizes).pack(side="right", padx=3)
            ttk.Button(row, text="עריכת רשימת חלקים…", command=self._edit_parts).pack(side="right", padx=3)
            fr = ttk.Frame(f)
            fr.pack(fill="x", padx=12, pady=6)
            ttk.Button(fr, text="בחר…", command=self._pick_root).pack(side="left")
            self.v_root = tk.StringVar(value=self.cfg["backup_root"])
            ttk.Entry(fr, textvariable=self.v_root).pack(side="left", fill="x", expand=True, padx=6)
            ttk.Label(fr, text="שמור לתיקייה:").pack(side="right")
            self.read_btn = ttk.Button(f, text="▶  התחל שאיבה", style="Big.TButton", command=self._read)
            self.read_btn.pack(pady=14)

        def _build_write(self):
            f = self.tab_write
            ttk.Label(f, text="צריבה כותבת קובץ לתוך חלק בטלפון. זו פעולה מסוכנת - קרא את לשונית ההסברים לפני הצריבה הראשונה.",
                      foreground="#b00020").pack(anchor="e", padx=12, pady=(10, 8))
            r1 = ttk.Frame(f)
            r1.pack(fill="x", padx=12, pady=4)
            self.v_wpart = tk.StringVar()
            self.cb_part = ttk.Combobox(r1, textvariable=self.v_wpart, state="readonly", width=24)
            self.cb_part.pack(side="right", padx=6)
            self.cb_part.bind("<<ComboboxSelected>>", lambda e: self._update_write_status())
            ttk.Label(r1, text="חלק לכתיבה:").pack(side="right")
            self.w_status = ttk.Label(f, text="")
            self.w_status.pack(anchor="e", padx=12, pady=2)
            r2 = ttk.Frame(f)
            r2.pack(fill="x", padx=12, pady=8)
            ttk.Button(r2, text="בחר…", command=self._pick_wfile).pack(side="left")
            self.v_wfile = tk.StringVar()
            ttk.Entry(r2, textvariable=self.v_wfile).pack(side="left", fill="x", expand=True, padx=6)
            ttk.Label(r2, text="קובץ לצריבה:").pack(side="right")
            self.v_verify = tk.BooleanVar(value=self.cfg["verify"])
            ttk.Checkbutton(f, text="אמת אחרי כתיבה (קריאה חוזרת והשוואה)", variable=self.v_verify).pack(
                anchor="e", padx=12, pady=4)
            self.write_btn = ttk.Button(f, text="▶  התחל צריבה", style="Big.TButton", command=self._write)
            self.write_btn.pack(pady=14)

        def _build_help(self):
            f = self.tab_help
            t = tk.Text(f, wrap="word", font=("Segoe UI", 11), padx=10, pady=8)
            sb = ttk.Scrollbar(f, command=t.yview)
            t.configure(yscrollcommand=sb.set)
            sb.pack(side="right", fill="y")
            t.pack(fill="both", expand=True)
            t.tag_configure("h", font=("Segoe UI", 12, "bold"), justify="right", spacing1=10, spacing3=3,
                            foreground="#0b5394")
            t.tag_configure("p", justify="right", spacing3=4)
            for tag, txt in HELP_TEXT:
                t.insert("end", txt + "\n", tag)
            t.configure(state="disabled")

        # ---------------- חלקים
        def _store_sel(self):
            for p in self.cfg["partitions"]:
                v = self.sel_vars.get(p["name"])
                if v is not None:
                    p["sel"] = v.get()

        def _rebuild_parts(self):
            self._store_sel()
            for w in self.parts_frame.winfo_children():
                w.destroy()
            self.sel_vars = {}
            for p in self.cfg["partitions"]:
                v = tk.BooleanVar(value=bool(p.get("sel")))
                self.sel_vars[p["name"]] = v
                info = "גודל %s" % p["size"] if p["size"] else "חסר גודל - אי אפשר לשאוב עד שמזינים גודל"
                if not p["addr"]:
                    info = "חסרה כתובת"
                if p["protected"]:
                    info += " | מוגן מכתיבה"
                ttk.Checkbutton(self.parts_frame, text="%s   (%s)" % (p["name"], info), variable=v).pack(
                    anchor="e", pady=1)
            names = [p["name"] for p in self.cfg["partitions"] if not p["protected"]]
            self.cb_part["values"] = names
            if names and self.v_wpart.get() not in names:
                self.v_wpart.set(names[0])
            self._update_write_status()

        def _select_all(self, val):
            for v in self.sel_vars.values():
                v.set(val)

        def _part(self, name):
            for p in self.cfg["partitions"]:
                if p["name"] == name:
                    return p
            return None

        def _update_write_status(self):
            p = self._part(self.v_wpart.get())
            if not p:
                self.w_status.config(text="", foreground="")
            elif p.get("backup") and os.path.isfile(p["backup"]):
                self.w_status.config(text="גיבוי: ✔ קיים (%s)" % p["backup"], foreground="#2b8a3e")
            else:
                self.w_status.config(text="גיבוי: ✘ אין - קודם שאב את החלק (או ייבא גדלים מגיבוי קיים)",
                                     foreground="#b00020")

        def _pick_root(self):
            d = filedialog.askdirectory()
            if d:
                self.v_root.set(os.path.normpath(d))

        def _pick_wfile(self):
            f = filedialog.askopenfilename(title="קובץ לצריבה")
            if f:
                self.v_wfile.set(os.path.normpath(f))

        def _import_sizes(self):
            d = filedialog.askdirectory(title="תיקיית הגיבויים (קבצי name.bin)")
            if not d:
                return
            found = {}
            for root, _, files in os.walk(d):
                for fn in files:
                    found[os.path.splitext(fn)[0].lower()] = os.path.join(root, fn)
            n = 0
            for p in self.cfg["partitions"]:
                fp = found.get(p["name"].lower())
                if fp:
                    p["size"] = hex(os.path.getsize(fp))
                    p["backup"] = fp
                    n += 1
                    self.q.put(("יובא %s: גודל %s מתוך %s" % (p["name"], p["size"], fp), "info"))
            if not n:
                self.q.put(("לא נמצאו בתיקייה קבצים בשמות החלקים (למשל mmi_res.bin).", "err"))
            self._rebuild_parts()
            save_config(self.cfg)

        def _edit_parts(self):
            self._store_sel()
            win = tk.Toplevel(self)
            win.title("עריכת רשימת חלקים")
            win.geometry("640x380")
            win.transient(self)
            tree = ttk.Treeview(win, columns=("name", "addr", "size", "prot"), show="headings", height=8,
                                selectmode="browse")
            for c, t, w in [("name", "שם", 140), ("addr", "כתובת", 150), ("size", "גודל", 130), ("prot", "מוגן", 70)]:
                tree.heading(c, text=t)
                tree.column(c, width=w)
            tree.pack(fill="x", padx=8, pady=8)
            vn, va, vs, vp = tk.StringVar(), tk.StringVar(), tk.StringVar(), tk.BooleanVar()

            def refresh():
                tree.delete(*tree.get_children())
                for i, p in enumerate(self.cfg["partitions"]):
                    tree.insert("", "end", iid=str(i), values=(p["name"], p["addr"], p["size"],
                                                               "כן" if p["protected"] else ""))

            def on_sel(_):
                s = tree.selection()
                if s:
                    p = self.cfg["partitions"][int(s[0])]
                    vn.set(p["name"]); va.set(p["addr"]); vs.set(p["size"]); vp.set(p["protected"])

            def upsert():
                name = vn.get().strip()
                if not name:
                    return
                try:
                    parse_int(va.get()); parse_int(vs.get())
                except ValueError:
                    messagebox.showerror("שגיאה", "כתובת וגודל חייבים להיות מספר (למשל 0x1700000)", parent=win)
                    return
                new = {"addr": va.get().strip(), "size": vs.get().strip(), "protected": vp.get()}
                p = self._part(name)
                if p:
                    p.update(new)
                else:
                    self.cfg["partitions"].append(dict(new, name=name, backup=""))
                refresh()

            def delete():
                s = tree.selection()
                if s:
                    del self.cfg["partitions"][int(s[0])]
                    refresh()

            tree.bind("<<TreeviewSelect>>", on_sel)
            fm = ttk.Frame(win)
            fm.pack(fill="x", padx=8)
            for label, var, w in [("שם", vn, 12), ("כתובת", va, 14), ("גודל", vs, 12)]:
                ttk.Label(fm, text=label).pack(side="left", padx=(6, 2))
                ttk.Entry(fm, textvariable=var, width=w).pack(side="left")
            ttk.Checkbutton(fm, text="מוגן", variable=vp).pack(side="left", padx=6)
            bf = ttk.Frame(win)
            bf.pack(fill="x", padx=8, pady=10)
            ttk.Button(bf, text="הוסף / עדכן", command=upsert).pack(side="left", padx=3)
            ttk.Button(bf, text="מחק", command=delete).pack(side="left", padx=3)

            def close():
                save_config(self.cfg)
                self._rebuild_parts()
                win.destroy()
            ttk.Button(bf, text="סגור", command=close).pack(side="right", padx=3)
            win.protocol("WM_DELETE_WINDOW", close)
            refresh()

        # ---------------- הגדרות
        def _settings(self):
            win = tk.Toplevel(self)
            win.title("הגדרות")
            win.transient(self)
            win.grab_set()
            vars_ = {}
            fields = [("tool", "קובץ spd_dump.exe", True), ("fdl1", "קובץ FDL1", True), ("fdl2", "קובץ FDL2", True),
                      ("fdl1_addr", "כתובת FDL1", False), ("fdl2_addr", "כתובת FDL2", False),
                      ("blk_size", "blk_size", False), ("wait", "המתנה לחיבור (שניות)", False),
                      ("extra_args", "ארגומנטים נוספים (לא חובה, למשל --kick)", False)]
            for r, (key, label, browse) in enumerate(fields):
                v = tk.StringVar(value=str(self.cfg[key]))
                vars_[key] = v
                ttk.Label(win, text=label).grid(row=r, column=2, sticky="e", padx=8, pady=3)
                ttk.Entry(win, textvariable=v, width=52).grid(row=r, column=1, pady=3)
                if browse:
                    def pick(v=v):
                        p = filedialog.askopenfilename(parent=win)
                        if p:
                            v.set(os.path.normpath(p))
                    ttk.Button(win, text="…", width=3, command=pick).grid(row=r, column=0, padx=4)
            r = len(fields)
            kc = tk.BooleanVar(value=self.cfg["keep_charge"])
            dr = tk.BooleanVar(value=self.cfg["dry_run"])
            ttk.Checkbutton(win, text="keep_charge (שמירת טעינה)", variable=kc).grid(
                row=r, column=1, sticky="e", pady=3)
            ttk.Checkbutton(win, text="מצב בדיקה: רק להציג את הפקודה, בלי להריץ", variable=dr).grid(
                row=r + 1, column=1, sticky="e", pady=3)
            wm = tk.StringVar(value=self.cfg["write_mode"])
            ttk.Label(win, text="שיטת כתיבה (לא נבדקה מול הטלפון)").grid(row=r + 2, column=2, sticky="e", padx=8)
            ttk.Combobox(win, textvariable=wm, values=list(WRITE_TEMPLATES), state="readonly", width=40).grid(
                row=r + 2, column=1, sticky="w", pady=3)

            def save():
                for k, v in vars_.items():
                    self.cfg[k] = v.get().strip()
                self.cfg["keep_charge"] = kc.get()
                self.cfg["dry_run"] = dr.get()
                self.cfg["write_mode"] = wm.get()
                save_config(self.cfg)
                win.destroy()
            bf = ttk.Frame(win)
            bf.grid(row=r + 3, column=0, columnspan=3, pady=10)
            ttk.Button(bf, text="הצג טבלת חלקים של הטלפון (print)",
                       command=lambda: (save(), self._print())).pack(side="left", padx=6)
            ttk.Button(bf, text="שמור וסגור", command=save).pack(side="left", padx=6)

        # ---------------- הרצת משימות
        def _sync_cfg(self):
            self.cfg["backup_root"] = self.v_root.get().strip()
            self.cfg["verify"] = self.v_verify.get()
            self._store_sel()
            save_config(self.cfg)

        def _set_busy(self, busy):
            self.busy = busy
            st = ["disabled"] if busy else ["!disabled"]
            self.read_btn.state(st)
            self.write_btn.state(st)
            self.stop_btn.state(["!disabled"] if busy else ["disabled"])
            if busy:
                self.pb.start(12)
            else:
                self.pb.stop()

        def _start(self, fn):
            if self.busy:
                return
            self._sync_cfg()
            self._set_busy(True)

            def work():
                try:
                    fn()
                except Exception as e:
                    self.q.put(("שגיאה פנימית: %s" % e, "err"))
                self.q.put((None, "done"))
            threading.Thread(target=work, daemon=True).start()

        def _poll(self):
            try:
                while True:
                    m, t = self.q.get_nowait()
                    if t == "done":
                        self._set_busy(False)
                        save_config(self.cfg)
                        self._update_write_status()
                    else:
                        self.logbox.insert("end", m + "\n", t)
                        self.logbox.see("end")
            except queue.Empty:
                pass
            self.after(100, self._poll)

        def _read(self):
            self._sync_cfg()
            parts = [p for p in self.cfg["partitions"] if p.get("sel")]
            if not parts:
                messagebox.showinfo("שאיבה", "לא סומן אף חלק. סמן לפחות חלק אחד.")
                return
            outdir = os.path.join(self.cfg["backup_root"], datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))

            def fn():
                res = self.engine.job_read(parts, outdir)
                for p in self.cfg["partitions"]:
                    if p["name"] in res:
                        p["backup"] = res[p["name"]]
            self._start(fn)

        def _write(self):
            self._sync_cfg()
            p = self._part(self.v_wpart.get())
            f = self.v_wfile.get().strip()
            if not p:
                messagebox.showinfo("צריבה", "בחר חלק לכתיבה.")
                return
            if not f or not os.path.isfile(f):
                messagebox.showinfo("צריבה", "בחר קובץ לצריבה.")
                return
            if not p.get("backup") or not os.path.isfile(p["backup"]):
                messagebox.showerror("צריבה", "אין גיבוי רשום של %s.\nקודם שאב אותו בלשונית שאיבה, או ייבא גיבוי קיים." % p["name"])
                return
            if not self.cfg["dry_run"]:
                msg = "לכתוב את:\n%s\n\nלחלק %s (כתובת %s)?\n\nגיבוי: %s" % (f, p["name"], p["addr"], p["backup"])
                if not messagebox.askyesno("אישור צריבה", msg):
                    return
                if p["name"].lower().startswith("user"):
                    t = simpledialog.askstring("אזהרה", "קלקול החלק user מונע אתחול הטלפון.\nהקלד את שם החלק כדי לאשר:")
                    if (t or "").strip().lower() != p["name"].lower():
                        return
            vdir = os.path.join(self.cfg["backup_root"], "verify")
            self._start(lambda: self.engine.job_write(p, f, vdir))

        def _print(self):
            self._start(self.engine.job_print)

        def _close(self):
            try:
                self._sync_cfg()
            except Exception:
                pass
            self.destroy()


def main():
    if not HAVE_TK:
        print("tkinter לא מותקן.")
        sys.exit(1)
    App().mainloop()


if __name__ == "__main__":
    main()

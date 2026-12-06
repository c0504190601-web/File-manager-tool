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
    "dry_run": True,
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
if HAVE_TK:
    class App(tk.Tk):
        BOOT_HELP = ("מצב הורדה: להוציא סוללה ← להחזיר ← להחזיק את מקש ה-boot ← לחבר USB.\n"
                     "לחץ על הפעולה לפני החיבור (ההמתנה לחיבור היא עד 300 שניות).")

        def __init__(self):
            super().__init__()
            self.title("SPD Flash Tool - UMS9117")
            self.geometry("980x780")
            self.cfg = load_config()
            self.q = queue.Queue()
            self.engine = Engine(self.cfg, lambda m, t="out": self.q.put((m, t)))
            self.busy = False
            self.vars = {}
            self._build()
            self._refresh_tree()
            self.after(100, self._poll)
            self.protocol("WM_DELETE_WINDOW", self._close)

        # --- בנייה
        def _build(self):
            ttk.Label(self, text=self.BOOT_HELP, foreground="#8a4b00", justify="right").pack(
                fill="x", padx=8, pady=(6, 2))

            box = ttk.LabelFrame(self, text="הגדרות כלי")
            box.pack(fill="x", padx=8, pady=4)
            rows = [("tool", "spd_dump.exe", True), ("fdl1", "FDL1", True), ("fdl2", "FDL2", True)]
            r = 0
            for key, label, browse in rows:
                self._entry(box, r, key, label, browse)
                r += 1
            sub = ttk.Frame(box)
            sub.grid(row=r, column=0, columnspan=3, sticky="we", pady=2)
            for key, label, w in [("fdl1_addr", "כתובת FDL1", 12), ("fdl2_addr", "כתובת FDL2", 12),
                                  ("blk_size", "blk_size", 8), ("wait", "המתנה (שנ')", 6),
                                  ("extra_args", "ארגומנטים נוספים", 14)]:
                ttk.Label(sub, text=label).pack(side="left", padx=(8, 2))
                v = tk.StringVar(value=str(self.cfg[key]))
                self.vars[key] = v
                ttk.Entry(sub, textvariable=v, width=w).pack(side="left")
            v = tk.BooleanVar(value=self.cfg["keep_charge"])
            self.vars["keep_charge"] = v
            ttk.Checkbutton(sub, text="keep_charge", variable=v).pack(side="left", padx=8)
            self._entry(box, r + 1, "backup_root", "תיקיית גיבויים", "dir")
            box.columnconfigure(1, weight=1)

            pf = ttk.LabelFrame(self, text="חלקים (✔ = נבחר לשאיבה)")
            pf.pack(fill="both", padx=8, pady=4, expand=False)
            cols = ("sel", "name", "addr", "size", "prot", "backup")
            self.tree = ttk.Treeview(pf, columns=cols, show="headings", height=6, selectmode="browse")
            for c, t, w in [("sel", "", 36), ("name", "שם", 110), ("addr", "כתובת", 120),
                            ("size", "גודל", 110), ("prot", "מוגן", 60), ("backup", "גיבוי אחרון", 440)]:
                self.tree.heading(c, text=t)
                self.tree.column(c, width=w, anchor="w")
            self.tree.pack(fill="x", padx=4, pady=4)
            self.tree.bind("<Button-1>", self._tree_click)
            self.tree.bind("<<TreeviewSelect>>", self._tree_select)

            ed = ttk.Frame(pf)
            ed.pack(fill="x", padx=4, pady=2)
            self.e_name, self.e_addr, self.e_size = tk.StringVar(), tk.StringVar(), tk.StringVar()
            self.e_prot = tk.BooleanVar()
            for label, var, w in [("שם", self.e_name, 12), ("כתובת", self.e_addr, 14), ("גודל", self.e_size, 12)]:
                ttk.Label(ed, text=label).pack(side="left", padx=(6, 2))
                ttk.Entry(ed, textvariable=var, width=w).pack(side="left")
            ttk.Checkbutton(ed, text="מוגן (קריאה בלבד)", variable=self.e_prot).pack(side="left", padx=6)
            ttk.Button(ed, text="הוסף / עדכן", command=self._upsert).pack(side="left", padx=2)
            ttk.Button(ed, text="מחק", command=self._delete).pack(side="left", padx=2)
            ttk.Button(ed, text="ייבא גדלים מתיקיית גיבוי…", command=self._import_sizes).pack(side="left", padx=8)

            ac = ttk.LabelFrame(self, text="פעולות")
            ac.pack(fill="x", padx=8, pady=4)
            self.btns = []
            for text, cmd in [("שאב נבחרים", self._read_selected), ("שאב את כל הגרסה", self._read_all),
                              ("צרוב לחלק הנבחר…", self._write_selected), ("הצג טבלת חלקים (print)", self._print)]:
                b = ttk.Button(ac, text=text, command=cmd)
                b.pack(side="left", padx=4, pady=4)
                self.btns.append(b)
            self.stop_btn = ttk.Button(ac, text="עצור", command=self.engine.stop, state="disabled")
            self.stop_btn.pack(side="left", padx=4)
            for key, label in [("dry_run", "הרצה יבשה (רק מדפיס פקודה)"), ("verify", "אמת אחרי כתיבה")]:
                v = tk.BooleanVar(value=self.cfg[key])
                self.vars[key] = v
                ttk.Checkbutton(ac, text=label, variable=v).pack(side="right", padx=6)
            wm = ttk.Frame(self)
            wm.pack(fill="x", padx=8)
            ttk.Label(wm, text="שיטת כתיבה (לא נבדקה מול הכלי - אפשר להחליף אם נכשל):").pack(side="left")
            v = tk.StringVar(value=self.cfg["write_mode"])
            self.vars["write_mode"] = v
            ttk.Combobox(wm, textvariable=v, values=list(WRITE_TEMPLATES), state="readonly", width=32).pack(
                side="left", padx=6)

            self.pb = ttk.Progressbar(self, mode="indeterminate")
            self.pb.pack(fill="x", padx=8, pady=4)
            lf = ttk.Frame(self)
            lf.pack(fill="both", expand=True, padx=8, pady=(0, 8))
            self.logbox = tk.Text(lf, height=14, bg="#111", fg="#ddd", font=("Consolas", 10), wrap="word")
            sb = ttk.Scrollbar(lf, command=self.logbox.yview)
            self.logbox.configure(yscrollcommand=sb.set)
            sb.pack(side="right", fill="y")
            self.logbox.pack(fill="both", expand=True)
            for tag, col in [("err", "#ff6b6b"), ("ok", "#69db7c"), ("cmd", "#74c0fc"),
                             ("info", "#ffd43b"), ("out", "#ddd")]:
                self.logbox.tag_configure(tag, foreground=col)

        def _entry(self, parent, row, key, label, browse):
            ttk.Label(parent, text=label).grid(row=row, column=2, sticky="e", padx=4)
            v = tk.StringVar(value=self.cfg[key])
            self.vars[key] = v
            ttk.Entry(parent, textvariable=v).grid(row=row, column=1, sticky="we", pady=1)
            if browse:
                def pick():
                    p = filedialog.askdirectory() if browse == "dir" else filedialog.askopenfilename()
                    if p:
                        v.set(os.path.normpath(p))
                ttk.Button(parent, text="…", width=3, command=pick).grid(row=row, column=0, padx=4)

        # --- חלקים
        def _refresh_tree(self):
            self.tree.delete(*self.tree.get_children())
            for i, p in enumerate(self.cfg["partitions"]):
                sel = "☑" if p.get("sel") else "☐"
                self.tree.insert("", "end", iid=str(i), values=(
                    sel, p["name"], p["addr"], p["size"], "כן" if p["protected"] else "", p.get("backup", "")))

        def _tree_click(self, ev):
            if self.tree.identify_region(ev.x, ev.y) == "cell" and self.tree.identify_column(ev.x) == "#1":
                iid = self.tree.identify_row(ev.y)
                if iid:
                    p = self.cfg["partitions"][int(iid)]
                    p["sel"] = not p.get("sel")
                    self._refresh_tree()
                    self.tree.selection_set(iid)
                    return "break"

        def _tree_select(self, _):
            s = self.tree.selection()
            if s:
                p = self.cfg["partitions"][int(s[0])]
                self.e_name.set(p["name"])
                self.e_addr.set(p["addr"])
                self.e_size.set(p["size"])
                self.e_prot.set(p["protected"])

        def _upsert(self):
            name = self.e_name.get().strip()
            if not name:
                return
            try:
                for f in (self.e_addr.get(), self.e_size.get()):
                    parse_int(f)
            except ValueError:
                messagebox.showerror("שגיאה", "כתובת/גודל חייבים להיות מספר (למשל 0x1700000)")
                return
            new = {"name": name, "addr": self.e_addr.get().strip(), "size": self.e_size.get().strip(),
                   "protected": self.e_prot.get(), "backup": ""}
            for p in self.cfg["partitions"]:
                if p["name"] == name:
                    p.update({k: new[k] for k in ("addr", "size", "protected")})
                    break
            else:
                self.cfg["partitions"].append(new)
            self._refresh_tree()

        def _delete(self):
            s = self.tree.selection()
            if s:
                del self.cfg["partitions"][int(s[0])]
                self._refresh_tree()

        def _import_sizes(self):
            d = filedialog.askdirectory(title="תיקיית הגיבויים (קבצי name.bin)")
            if not d:
                return
            found = {}
            for root, _, files in os.walk(d):
                for f in files:
                    found[os.path.splitext(f)[0].lower()] = os.path.join(root, f)
            n = 0
            for p in self.cfg["partitions"]:
                fp = found.get(p["name"].lower())
                if fp:
                    p["size"] = hex(os.path.getsize(fp))
                    p["backup"] = fp
                    n += 1
                    self.q.put(("יובא %s: גודל %s ← %s" % (p["name"], p["size"], fp), "info"))
            if not n:
                self.q.put(("לא נמצאו קבצים בשמות החלקים (name.bin) בתיקייה.", "err"))
            self._refresh_tree()

        # --- הרצת משימות
        def _sync_cfg(self):
            for k, v in self.vars.items():
                self.cfg[k] = v.get()
            save_config(self.cfg)

        def _start(self, fn):
            if self.busy:
                return
            self._sync_cfg()
            self.busy = True
            for b in self.btns:
                b.state(["disabled"])
            self.stop_btn.state(["!disabled"])
            self.pb.start(12)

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
                        self.busy = False
                        self.pb.stop()
                        for b in self.btns:
                            b.state(["!disabled"])
                        self.stop_btn.state(["disabled"])
                        self._sync_cfg()
                        self._refresh_tree()
                    else:
                        self.logbox.insert("end", m + "\n", t)
                        self.logbox.see("end")
            except queue.Empty:
                pass
            self.after(100, self._poll)

        def _outdir(self):
            return os.path.join(self.cfg["backup_root"], datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))

        def _do_read(self, parts):
            if not parts:
                messagebox.showinfo("שאיבה", "לא נבחרו חלקים (סמן ☑ בעמודה הראשונה).")
                return
            outdir = self._outdir()

            def fn():
                res = self.engine.job_read(parts, outdir)
                for p in self.cfg["partitions"]:
                    if p["name"] in res:
                        p["backup"] = res[p["name"]]
            self._start(fn)

        def _read_selected(self):
            self._sync_cfg()
            self._do_read([p for p in self.cfg["partitions"] if p.get("sel")])

        def _read_all(self):
            self._sync_cfg()
            self._do_read(list(self.cfg["partitions"]))

        def _write_selected(self):
            self._sync_cfg()
            s = self.tree.selection()
            if not s:
                messagebox.showinfo("צריבה", "בחר שורה (לחיצה על השם) של החלק לכתיבה.")
                return
            p = self.cfg["partitions"][int(s[0])]
            if p["protected"]:
                messagebox.showerror("צריבה", "החלק %s מוגן ואי אפשר לכתוב אליו." % p["name"])
                return
            if not p.get("backup") or not os.path.isfile(p["backup"]):
                messagebox.showerror("צריבה", "אין גיבוי רשום של %s.\nקודם שאב אותו, או ייבא גדלים מתיקיית הגיבוי הקיימת." % p["name"])
                return
            f = filedialog.askopenfilename(title="קובץ לצריבה לחלק %s" % p["name"])
            if not f:
                return
            msg = ("לכתוב את:\n%s\n\nלחלק %s (כתובת %s)?\n\nגיבוי: %s" % (f, p["name"], p["addr"], p["backup"]))
            if not self.cfg["dry_run"]:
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
            self._sync_cfg()
            self.destroy()


def main():
    if not HAVE_TK:
        print("tkinter לא מותקן.")
        sys.exit(1)
    App().mainloop()


if __name__ == "__main__":
    main()

# ======================================================================
# CoolAutomation - CoolMaster Driver  (single module, simple style)
#
# FLOW IN SHORT
#   init()      -> loads config.json and the UI settings
#   startDrv()  -> starts ONE background thread (runLoop) that
#                   1. connects to the CoolMaster over TCP, retries every 5 s
#                   2. every few seconds adds the polling commands to the request list (rqstArr)
#                   3. takes the FIRST request from the list, sends it, waits up to 8 s for the
#                      reply and hands the reply to hdlRes() which updates the JSON
#   getDev()    -> "Get Devices" button: set, line, ls+, then swing/lock checks -> JSON
#   pwrCt(), modeCt(), fanCt(), tmpUp(), tmpDn(), tmpSet(), swgCt(), lckCt()
#               -> control functions: they only ADD a request to the list.
#                  When the CoolMaster answers OK, hdlRes() updates the JSON.
# ======================================================================
import re
import socket
import threading
import time
from datetime import datetime as dt
from json import JSONDecodeError, dumps, loads
from os import makedirs, path, remove, replace
from os.path import exists
from typing import ClassVar


# Declaration Layer
class Drv:
    # Paths
    bDir = path.dirname(path.abspath(__file__))
    pDir = path.join(bDir, "Logs")
    fPth = path.join(pDir, "CoolMaster.log")  # log file
    cPth = path.join(bDir, "config.json")  # the JSON file
    if not exists(pDir):
        makedirs(pDir)
    if exists(fPth):
        remove(fPth)
    # Locks and thread
    lck = threading.RLock()  # protects the JSON and the request list
    lgl = threading.Lock()  # protects the log file
    stp = threading.Event()  # set when the driver must stop
    thr = None  # the background thread
    # Connection
    sock = None  # TCP socket
    conn = False  # True while connected
    buf = ""  # text received but not processed yet
    state = "stopped"  # stopped / connecting / connected / disconnected
    onSt = None  # optional: the UI can set a function(state_text)
    # Requests and polling
    rqstArr: ClassVar[list] = []  # the request list, first in first out
    pollLeft = 0  # poll requests still waiting in the list
    nxtPol = 0.0  # time of the next poll
    lastTxt = ""  # last text saved in config.json
    unk: ClassVar[list] = []  # units found on the device but not in the JSON (already reported)
    appliedScale = None  # temperature scale last accepted by the connected device


class Dev:
    # Settings that come from the UI (not saved in config.json)
    ui: ClassVar[dict] = {
        "ip": "",                 # Required CoolMaster IP address entered in the UI
        "temperature_unit": 0,    # 0 = Celsius, 1 = Fahrenheit
    }


# Global State
jDat = {}  # the JSON: temp_scale, Globalpower, lines, line, units
devDta = {}  # data collected by Get Devices (only copied to jDat when everything worked)

# Settings
TCP_PORT = 10102  # CoolMaster TCP port
RSP_TMO = 8.0  # seconds to wait for one reply
RCN_SEC = 5.0  # seconds between connection attempts
SND_GAP = 0.1  # pause between two commands (100 ms)
STL_SEC = 2.0  # after a control command wait this long before polling again
RCN_ON_TMO = True  # True: no reply in 8 s -> reconnect.  False: ignore it, take the next request
POLL_SEC = 10.0  # fixed polling interval; no polling choice is requested from the UI

# Brand rules (edit these lists if a brand behaves differently)
FAN_SPD = ["VLow", "Low", "Med", "High", "Top", "Auto"]
SWG_BRD = ["SA", "MD", "TO"]  # brands that can have swing
LCK_BRD = ["SA", "DK", "MD", "TO"]  # brands that can have lock

# Control choices
MODES = {"cool": "Cool", "heat": "Heat", "fan": "Fan", "dry": "Dry", "auto": "Auto"}  # choice -> what ls+ prints
FANS = {  # choice -> [letter sent, what ls+ prints]
    "very_low": ["v", "VLow"], "low": ["l", "Low"], "medium": ["m", "Med"],
    "high": ["h", "High"], "top": ["t", "Top"], "auto": ["a", "Auto"],
}

SWINGS = {  # 7 choices -> letter sent
    "horizontal": "h", "vertical": "v", "auto": "a",
    "30": "3", "45": "4", "60": "6", "stop": "x",
}
LOCKS = {  # 10 choices -> [text sent, lock option the brand must support]
    "full_lock": ["+", "full"], "full_unlock": ["-", "full"],
    "lock_onoff": ["+o", "o"], "unlock_onoff": ["-o", "o"],
    "lock_mode": ["+m", "m"], "unlock_mode": ["-m", "m"],
    "lock_temp": ["+t", "t"], "unlock_temp": ["-t", "t"],
    "lock_on": ["+n", "n"], "unlock_on": ["-n", "n"],
}

# Error texts the CoolMaster can answer with (the last line of a reply is "OK" or one of these)
ERR_TXT = [
    "no uid", "not strict uid", "bad format", "failed", "line unused",
    "unknown command", "bad hvac line", "bad function", "bad line type",
    "bad parameter", "bad gpio", "sddp disabled", "virtual address in use",
    "bad property", "number of lines exceeded",
    "warning! dip switch state incorrect", "sddp not initialized",
    "collision", "unsupported feature", "incorrect indoor type",
    "incorrect indoor type chosen", "no ack from indoor",
    "time out on receive", "cs error in received message",
    "line init in progress...", "line error", "feed disabled",
    "hdl not initialized", "hdl db overflow", "hdl eth disabled",
    "uid not found", "strict uid not found", "indoor removed", "db overflow",
    "group db overflow", "va db overflow", "fdb5 overflow", "link db overflow",
    "no coolhub line", "auto visibility failed", "link already exists",
    "knx db overflow", "knx not connected", "knx line not started",
]

BASE_KEYS = ["power", "set_temp", "room_temp", "mode", "error", "filter", "demand"]


class dbg:  # USAGE: dbg.log('msg') | dbg.err('msg')
    @staticmethod
    def gtDate():
        nw = dt.now()
        ms = str(round(int(nw.strftime("%f")) / 1000))
        return nw.strftime("%d.%b.%Y %H:%M:%S:") + ms + ":: "

    @staticmethod
    def _log(m, typ):
        txt = f"{dbg.gtDate()}-[{typ}]: {m}"
        print(txt)
        with Drv.lgl, open(Drv.fPth, "a") as f:
            f.write(txt + "\n")

    @staticmethod
    def err(m):
        dbg._log(m, "Err")

    @staticmethod
    def log(m):
        dbg._log(m, "Log")


#####################################################
################ Brand Rules Layer ##################
#####################################################

def brdCode(brd):  # Function to get the brand code. 'SA U00/G02' -> 'SA'
    if not brd:
        return ""
    return str(brd).strip().split()[0].upper()

def hasSwing(brd):  # Function to check if the brand can have swing
    return brdCode(brd) in SWG_BRD

def hasLock(brd):  # Function to check if the brand can have lock
    return brdCode(brd) in LCK_BRD

def lckOpts(brd):  # Function to get the lock options of a brand. full, o = on/off, m = mode, t = set temp, n = on
    cd = brdCode(brd)
    if cd not in LCK_BRD:
        return []
    opts = ["full", "o", "m", "t"]
    if cd in ["DK", "SA"]:
        opts.append("n")
    return opts

def tmpLim(scl):  # Function to get the lowest and highest set temperature
    if str(scl).upper() == "C":
        return 16, 30
    return 61, 86

def lineOf(uid):  # Function to get the line of a unit. 'L1.101' -> 'L1'
    return uid.split(".")[0]


#####################################################
############## Command Building Layer ###############
#####################################################

def prsTgt(txt):  # Function to read a target: 'all' / 'L1' / 'L1.101' -> (kind, name). (None, None) if invalid
    txt = str(txt).strip().upper()
    if txt == "ALL":
        return "all", ""
    if re.fullmatch(r"L\d", txt):
        return "line", txt
    if re.fullmatch(r"L\d\.\w+", txt):
        return "unit", txt
    dbg.err(f"Invalid target '{txt}'. Use 'all', a line like L1, or a unit like L1.101")
    return None, None

def bldCmd(verb, kind, name, arg=""):  # Function to build a command. ('cool','line','L1') -> 'cool L1*'
    wrd = ""
    if kind == "unit":
        wrd = name
    elif kind == "line":
        wrd = name + "*"  # L1* = every unit on line L1
    cmd = verb
    if wrd != "":
        cmd = cmd + " " + wrd
    if arg != "":
        cmd = cmd + " " + arg
    return cmd

def pwrCmd(isOn, kind, name):  # Function to build the power command
    if kind == "all":
        return "allon" if isOn else "alloff"
    return bldCmd("on" if isOn else "off", kind, name)


#####################################################
################## JSON Layer #######################
#####################################################

def ldJson():  # Function to load config.json
    global jDat
    ld = {}
    if exists(Drv.cPth):
        try:
            with open(Drv.cPth, encoding="utf-8") as f:
                ld = loads(f.read())
        except (JSONDecodeError, OSError) as e:
            dbg.err(f"Cannot read config.json: {e}")
            ld = {}
    for k in Dev.ui:  # UI settings
        ld.pop(k, None)
    jDat = {"temp_scale": "C", "Globalpower": "OFF", "lines": {}, "line": {}, "units": {}}
    jDat.update(ld)
    Drv.lastTxt = dumps(jDat, indent=2) if exists(Drv.cPth) else ""

def svJson():  # Function to save config.json (only if something changed)
    with Drv.lck:
        txt = dumps(jDat, indent=2)
        if txt == Drv.lastTxt:
            return False
        try:
            with open(Drv.cPth + ".tmp", "w", encoding="utf-8") as f:
                f.write(txt)
            replace(Drv.cPth + ".tmp", Drv.cPth)  # replace in one step: no half written file
        except OSError as e:
            dbg.err(f"Cannot save config.json: {e}")
            return False
        Drv.lastTxt = txt
        return True

def getJson():  # Function to get a copy of the JSON for the UI
    with Drv.lck:
        return loads(dumps(jDat))

def lckSum(raw):  # Function to turn the lock text into Locked / Unlocked / Partial. '-o -m -t' -> Unlocked
    tkn = raw.split()
    nPls = 0
    for t in tkn:
        if t.startswith("+"):
            nPls = nPls + 1
    if nPls == 0:
        return "Unlocked"
    if nPls == len(tkn):
        return "Locked"
    return "Partial"

def mkUnit(row, brd, swg=None, lck=None):  # Function to build one unit object. swg/lck = None if not supported
    st = {}
    for k in BASE_KEYS:
        st[k] = row[k]
    ctl = ["power", "mode", "temperature"]  # temperature = +1 / -1 / slider
    if row["fan"] in FAN_SPD:
        st["fan"] = row["fan"]
        ctl.append("fan_speed")
    if swg is not None:
        st["swing"] = swg
        ctl.append("swing")
    if lck is not None:
        st["lock"] = lckSum(lck)
        st["lock_raw"] = lck
        ctl.append("lock")
    st["online"] = True
    unit = {"uid": row["uid"], "line": lineOf(row["uid"]), "brand": brd, "controls": ctl, "state": st}
    if lck is not None:
        unit["lock_options"] = lckOpts(brd)
    return unit

def updUnit(unit, row):  # Function to copy a fresh ls+ row into a unit
    st = unit["state"]
    for k in BASE_KEYS:
        st[k] = row[k]
    if "fan" in st:
        st["fan"] = row["fan"]
    st["online"] = True

def cmnMix(vals):  # Function to get the common value of a list, or 'Mixed' if they differ
    for v in vals:
        if v != vals[0]:
            return "Mixed"
    return vals[0]

def mkLine(units):  # Function to build the summary object of one line
    sts = []
    for u in units:
        if u["state"].get("online", True):
            sts.append(u["state"])
    if len(sts) == 0:  # no unit online: use all of them
        for u in units:
            sts.append(u["state"])
    anyOn = False
    allOk = True
    sets = []
    rooms = []
    modes = []
    for s in sts:
        if s["power"] == "ON":
            anyOn = True
        if s["error"] != "OK":
            allOk = False
        sets.append(s["set_temp"])
        rooms.append(s["room_temp"])
        modes.append(s["mode"])
    ln = {
        "power": "ON" if anyOn else "OFF",
        "set_temp": cmnMix(sets),
        "room_temp": round(sum(rooms) / len(rooms), 1),
        "mode": cmnMix(modes),
        "error": "OK" if allOk else "Error",
    }
    for k in ["fan", "swing", "lock"]:  # only if at least one unit has the key
        vals = []
        for s in sts:
            if k in s:
                vals.append(s[k])
        if len(vals) > 0:
            ln[k] = cmnMix(vals)
    return ln

def rbldJson():  # Function to recompute the line objects and Globalpower. Call it inside 'with Drv.lck'
    byLn = {}
    for uid, u in jDat["units"].items():
        if u["line"] not in byLn:
            byLn[u["line"]] = []
        byLn[u["line"]].append(u)
    jDat["line"] = {}
    for ln in sorted(byLn):
        jDat["line"][ln] = mkLine(byLn[ln])
    jDat["Globalpower"] = "OFF"
    for uid, u in jDat["units"].items():
        if u["state"]["power"] == "ON":
            jDat["Globalpower"] = "ON"

def updState(uids, key, val):  # Function to set state[key] = val for the units that have the key
    with Drv.lck:
        for uid in uids:
            u = jDat["units"].get(uid)
            if u is not None and key in u["state"]:
                u["state"][key] = val
        rbldJson()
        svJson()

def shfTmp(uids, dlt):  # Function to add dlt (+1 / -1) to the set temperature of the units
    with Drv.lck:
        lo, hi = tmpLim(jDat.get("temp_scale", "C"))
        for uid in uids:
            u = jDat["units"].get(uid)
            if u is not None:
                v = u["state"]["set_temp"] + dlt
                u["state"]["set_temp"] = max(lo, min(hi, v))
        rbldJson()
        svJson()

def updLock(uid, raw):  # Function to store the lock text of one unit
    with Drv.lck:
        u = jDat["units"].get(uid)
        if u is not None and "lock" in u["state"]:
            u["state"]["lock"] = lckSum(raw)
            u["state"]["lock_raw"] = raw
        rbldJson()
        svJson()


#####################################################
############## UI Settings Layer ####################
#####################################################

def getScale():  # Function to get the temperature scale: C or F
    return "F" if int(Dev.ui["temperature_unit"]) == 1 else "C"

def getDeviceIp():  # Function to get the required device IP address from the UI
    return Dev.ui["ip"].strip()

def getPoll():  # Function to get the polling interval in seconds
    return POLL_SEC

def cnfChn(cfg):  # Configuration change handler. cfg = dictionary of UI settings. Returns True if applied
    if not isinstance(cfg, dict):
        dbg.err("Config change: settings must be a dictionary")
        return False
    unknown = set(cfg) - set(Dev.ui)
    if unknown:
        dbg.err(f"Config change: unsupported setting(s): {', '.join(sorted(unknown))}")
        return False
    new = Dev.ui.copy()
    new.update(cfg)
    try:
        if not isinstance(new["ip"], str):
            raise ValueError("ip must be a text address")
        new["ip"] = new["ip"].strip()
        if new["ip"] == "":
            raise ValueError("ip is required; enter the CoolMaster IP address")
        if any(ch.isspace() for ch in new["ip"]):
            raise ValueError("ip must not contain spaces")
        new["temperature_unit"] = int(new["temperature_unit"])
        if new["temperature_unit"] not in (0, 1):
            raise ValueError("temperature_unit must be 0 (Celsius) or 1 (Fahrenheit)")
    except (ValueError, TypeError, KeyError) as e:
        dbg.err(f"Config change: invalid setting: {e}")
        return False
    pending = []
    with Drv.lck:
        old_ip = getDeviceIp()
        Dev.ui = new
        ip_changed = old_ip != getDeviceIp()
        if ip_changed:
            pending = list(Drv.rqstArr)
            Drv.rqstArr.clear()
            Drv.pollLeft = 0
            Drv.nxtPol = 0.0
        jDat["temp_scale"] = getScale()
        svJson()
    if ip_changed:
        clsConn()
        setSt("disconnected")
        for rqst in pending:
            rqst["sts"] = 3
            rqst["rpl"] = []
            rqst["evt"].set()
    dbg.log(f"Config change: TCP, {getScale()}, poll every {getPoll()} s")
    return True


#####################################################
############ Communication Layer (device) ###########
#####################################################

def setSt(txt):  # Function to change the connection state
    if txt == Drv.state:
        return
    Drv.state = txt
    dbg.log(f"Connection state: {txt}")
    if Drv.onSt is not None:
        Drv.onSt(txt)

def opnConn():  # Function to open the TCP connection. Returns True if connected
    setSt("connecting")
    try:
        ip = getDeviceIp()
        if ip == "":
            raise ValueError("No device IP set; enter the CoolMaster IP address in the UI")
        Drv.sock = socket.create_connection((ip, int(jDat.get("port", TCP_PORT))), timeout=5)
        Drv.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except (OSError, TypeError, ValueError) as e:
        dbg.err(f"Connect failed, retry in {RCN_SEC}s: {e}")
        clsConn()
        setSt("disconnected")
        return False
    Drv.buf = ""
    Drv.conn = True
    Drv.appliedScale = None
    Drv.nxtPol = 0.0  # poll right away
    setSt("connected")
    return True

def clsConn():  # Function to close the connection
    if Drv.sock is not None:
        try:
            Drv.sock.close()
        except OSError:
            pass
    Drv.sock = None
    Drv.conn = False
    Drv.buf = ""

def dsc():  # Function to disconnect and wait before the next connection attempt
    clsConn()
    setSt("disconnected")
    Drv.stp.wait(RCN_SEC)  # returns early if the driver is stopped

def wrtRaw(data):  # Function to write bytes to the device
    sock = Drv.sock
    if sock is None:
        raise OSError("TCP connection is closed")
    sock.settimeout(5)
    sock.sendall(data)

def rdRaw(tmo):  # Function to read what arrives within tmo seconds. Returns (sts, text)
    sock = Drv.sock
    if sock is None:
        return 3, ""
    try:
        sock.settimeout(tmo)
        ch = sock.recv(4096)
    except socket.timeout:
        return 2, ""
    except OSError:
        return 3, ""
    if not ch:
        return 3, ""  # the device closed the connection
    return 0, ch.decode("ascii", errors="replace")

def clrIn():  # Function to throw away old bytes (a late reply, the '>' prompt) before a new command
    sock = Drv.sock
    if sock is None:
        raise OSError("TCP connection is closed")
    Drv.buf = ""
    sock.settimeout(0.0)
    while True:
        try:
            ch = sock.recv(4096)
        except BlockingIOError:
            return  # nothing left to read
        if not ch:
            raise OSError("connection closed by the device")

def rdLine(dl):  # Function to read one line before the deadline dl. Returns (sts, line)
    while "\n" not in Drv.buf:
        rem = dl - time.time()
        if rem <= 0:
            return 2, ""
        sts, txt = rdRaw(rem)
        if sts != 0:
            return sts, ""
        Drv.buf = Drv.buf + txt
    line, Drv.buf = Drv.buf.split("\n", 1)
    return 0, line.strip().lstrip(">").strip()  # the '>' prompt may sit in front of a line

def clsRpl(line):  # Function to classify a reply line: 'ok', 'err' or 'dat' (data)
    low = line.lower()
    if low == "ok" or low.startswith("ok,"):
        return "ok"
    if re.fullmatch(r"error:\d+", low) or low in ERR_TXT or low.startswith("modbus error"):
        return "err"
    return "dat"

def sndCmd(cmd):  # Function to send ONE command and wait for the reply. Returns (sts, lines)
    # sts: 0 = OK, 1 = the device answered with an error, 2 = no reply in time, 3 = connection lost
    if not Drv.conn:
        return 3, []
    try:
        clrIn()
        wrtRaw((cmd + "\r\n").encode("ascii"))
    except OSError as e:
        dbg.err(f"Send failed: {e}")
        clsConn()
        return 3, []
    dl = time.time() + RSP_TMO  # ONE timer for the whole reply
    dat = []
    while True:
        sts, line = rdLine(dl)
        if sts == 3:
            clsConn()
            return 3, []
        if sts == 2:
            return 2, []
        if line == "" or line == cmd:  # blank line or echo
            continue
        knd = clsRpl(line)
        if knd == "ok":
            return 0, dat
        if knd == "err":
            return 1, [line]
        dat.append(line)


#####################################################
############### Reply Reading Layer #################
#####################################################

def prsDeg(lines):  # Function to read 'deg C/F : C' from the set reply. Returns 'C', 'F' or None
    for ln in lines:
        m = re.fullmatch(r"deg\s*C/F\s*:?\s*([CcFf])", ln)
        if m:
            return m.group(1).upper()
    return None

def prsLnTy(lines):  # Function to read the line reply. 'L1: SA U00/G02 ...' -> {'L1': 'SA'}
    types = {}
    for ln in lines:
        m = re.match(r"^L(\d)\s*:\s*(\S+)", ln)
        if m:
            types["L" + m.group(1)] = m.group(2)
    return types

def numOf(tkn):  # Function to turn '25C' into 25
    v = float(tkn[:-1])
    return int(v) if v.is_integer() else v

def prsLs(lines):  # Function to read the ls+ reply. Returns {uid: row}
    # One line:  L1.101 ON 25C 24C Low Cool OK - 1
    #            UID    power SET ROOM fan mode error filter demand     (SET temp comes first!)
    rows = {}
    for ln in lines:
        t = ln.split()
        if len(t) < 9 or not re.fullmatch(r"L\d\.\w+", t[0]) or t[1] not in ("ON", "OFF"):
            continue  # not a unit line
        if not (re.fullmatch(r"-?\d+(\.\d+)?[CF]", t[2], re.I) and re.fullmatch(r"-?\d+(\.\d+)?[CF]", t[3], re.I)):
            continue
        rows[t[0]] = {
            "uid": t[0], "power": t[1],
            "set_temp": numOf(t[2]), "room_temp": numOf(t[3]), "scale": t[2][-1].upper(),
            "fan": t[4], "mode": t[5], "error": t[6],
            "filter": t[7] == "#", "demand": t[8] == "1",
        }
    return rows

def fstVal(lines):  # Function to get the first data line of a reply (used for query and lock)
    if len(lines) > 0:
        return lines[0]
    return None


#####################################################
############## Request List Layer ###################
#####################################################

# A request is a dictionary:
#   cmd   the text to send            typ  "poll" / "ctl" (control) / "ask" (Get Devices)
#   act   what to do with the reply   uids the units the reply is about     val  a value for the action
#   sts   result (0 OK, 1 error, 2 no reply, 3 lost)      rpl  the reply lines      evt  set when finished

def addQue(cmd, typ, act, uids=None, val=None):  # Function to add a request to the END of the list
    rqst = {
        "cmd": cmd, "typ": typ, "act": act, "uids": uids or [], "val": val,
        "kind": "", "name": "", "sts": None, "rpl": [], "evt": threading.Event(),
    }
    with Drv.lck:
        Drv.rqstArr.append(rqst)
        n = len(Drv.rqstArr)
    if typ != "poll":
        dbg.log(f"Request queued: {cmd or act} (queue length: {n})")
    return rqst

def prpCmd(rqst):  # Function to get the text to send. A toggle decides here, at the moment of sending
    if rqst["act"] == "tglPwr":
        anyOn = False
        with Drv.lck:
            for uid in rqst["uids"]:
                u = jDat["units"].get(uid)
                if u is not None and u["state"]["power"] == "ON":
                    anyOn = True
        rqst["val"] = "OFF" if anyOn else "ON"
        rqst["cmd"] = pwrCmd(rqst["val"] == "ON", rqst["kind"], rqst["name"])
    return rqst["cmd"]

def sndRqst():  # Function to take the FIRST request from the list, send it and handle the reply
    with Drv.lck:
        rqst = Drv.rqstArr.pop(0) if len(Drv.rqstArr) > 0 else None
    if rqst is None:
        time.sleep(0.1)  # nothing to send
        return
    cmd = prpCmd(rqst)
    sts, rpl = sndCmd(cmd)  # waits up to 8 s
    rqst["sts"] = sts
    rqst["rpl"] = rpl
    if sts == 0:
        hdlRes(rqst)  # OK: update the JSON
    elif sts == 1:
        dbg.err(f"'{cmd}' refused by the device: {rpl}")
    elif sts == 2:
        dbg.err(f"No response to '{cmd}' in {RSP_TMO}s")
        with Drv.lck:
            pending = list(Drv.rqstArr)
            Drv.rqstArr.clear()
            Drv.pollLeft = 0
            Drv.nxtPol = 0.0
        for waiting in pending:
            waiting["sts"] = 3
            waiting["rpl"] = []
            waiting["evt"].set()
        if pending:
            dbg.log(f"Cleared {len(pending)} queued request(s) after response timeout")
        if RCN_ON_TMO:
            dsc()
    else:
        dbg.err(f"Connection lost while sending '{cmd}'")
        dsc()
    rqst["evt"].set()  # wakes up anyone waiting for this request (askCmd)
    if rqst["typ"] == "poll":
        Drv.pollLeft = max(0, Drv.pollLeft - 1)
    elif rqst["typ"] == "ctl":
        Drv.nxtPol = max(Drv.nxtPol, time.time() + STL_SEC)  # give the air conditioner time to react
    time.sleep(SND_GAP)  # 100 ms between two commands


#####################################################
############## Reply Handling Layer #################
#####################################################

def hdlRes(rqst):  # Handles the reply of a request that was answered OK: updates the JSON
    act = rqst["act"]
    uids = rqst["uids"]
    val = rqst["val"]
    rpl = rqst["rpl"]
    # --- polling replies ---
    if act == "pollLs":
        hdlLs(rpl)
    elif act == "pollSw":
        updState(uids, "swing", fstVal(rpl))
    elif act == "pollLk" or act == "rdLck":
        updLock(uids[0], fstVal(rpl))
    # --- control replies ---
    elif act == "setPwr" or act == "tglPwr":
        updState(uids, "power", val)
    elif act == "setMode":
        updState(uids, "mode", val)
    elif act == "setFan":
        updState(uids, "fan", val)
    elif act == "shiftTmp":
        shfTmp(uids, val)
    elif act == "setTmp":
        updState(uids, "set_temp", val)
    elif act == "setSwg":
        updState(uids, "swing", val)
    elif act == "setLck":
        # The lock text differs per brand, so read the real lock state back
        for uid in uids:
            addQue("lock " + uid, "ctl", "rdLck", [uid])

def hdlLs(rpl):  # Function to update all units from the ls+ reply
    rows = prsLs(rpl)
    with Drv.lck:
        for uid, u in jDat["units"].items():
            if uid in rows:
                updUnit(u, rows[uid])
            else:
                u["state"]["online"] = False  # unit missing from the reply
        jDat["temp_scale"] = getScale()
        for uid in rows:
            if uid not in jDat["units"] and uid not in Drv.unk:
                dbg.log(f"{uid} is on the device but not in the JSON, run Get Devices")
                Drv.unk.append(uid)
        rbldJson()
        svJson()


#####################################################
################## Polling Layer ####################
#####################################################

def addPoll():  # Function to add the polling requests when it is time (and the last poll is finished)
    if Drv.pollLeft > 0 or time.time() < Drv.nxtPol:
        return
    with Drv.lck:
        units = list(jDat["units"].items())
    addQue("ls+", "poll", "pollLs")  # everything in one command
    n = 1
    for uid, u in units:
        if "swing" in u["controls"]:
            addQue("query " + uid + " s", "poll", "pollSw", [uid])
            n = n + 1
    for uid, u in units:
        if "lock" in u["controls"]:
            addQue("lock " + uid, "poll", "pollLk", [uid])
            n = n + 1
    Drv.pollLeft = n
    Drv.nxtPol = time.time() + getPoll()

def runLoop():  # The background thread: connect, add polling requests, send the requests one by one
    while not Drv.stp.is_set():
        if not Drv.conn:
            if not opnConn():
                Drv.stp.wait(RCN_SEC)  # wait 5 s, then try again
                continue
        scale = getScale()
        if Drv.appliedScale != scale:
            cmd = f"set deg {scale.lower()}"
            sts, rpl = sndCmd(cmd)
            if sts == 0:
                Drv.appliedScale = scale
                dbg.log(f"Device temperature scale set to {scale}")
            else:
                dbg.err(f"Unable to set device temperature scale with '{cmd}' (sts={sts}, reply={rpl})")
                dsc()
                continue
            continue
        addPoll()
        sndRqst()

def startDrv():  # Function to start the background thread
    if Drv.thr is not None and Drv.thr.is_alive():
        return
    Drv.stp.clear()
    Drv.thr = threading.Thread(target=runLoop, daemon=True)
    Drv.thr.start()
    dbg.log("Driver started")

def stopDrv():  # Function to stop the background thread and close the connection
    Drv.stp.set()
    if Drv.thr is not None:
        Drv.thr.join(RSP_TMO + 2)
    clsConn()
    with Drv.lck:
        pend = list(Drv.rqstArr)
        Drv.rqstArr.clear()
    for r in pend:  # wake up anyone still waiting
        r["sts"] = 3
        r["evt"].set()
    setSt("stopped")
    dbg.log("Driver stopped")


#####################################################
############## Get Devices Layer ####################
#####################################################

def askCmd(cmd):  # Function to put a command in the list, wait for its turn. Returns (sts, lines)
    rqst = addQue(cmd, "ask", "ask")
    if not rqst["evt"].wait(120):
        return 2, []
    return rqst["sts"], rqst["rpl"]

def bldData():  # Function to collect the devices: set, line, ls+, then swing / lock checks. Returns True if all worked
    global devDta
    devDta.clear()

    # STEP 1 - set: the temperature scale of the device
    sts, rpl = askCmd("set")
    if sts != 0:
        dbg.err(f"Unable to get a reply to 'set' (sts={sts})")
        return False
    devDta["devScale"] = prsDeg(rpl)

    # STEP 2 - line: the brand of every line
    sts, rpl = askCmd("line")
    if sts != 0:
        dbg.err(f"Unable to get a reply to 'line' (sts={sts})")
        return False
    devDta["lines"] = prsLnTy(rpl)

    # STEP 3 - ls+: every unit (also the hidden ones)
    sts, rpl = askCmd("ls+")
    if sts != 0:
        dbg.err(f"Unable to get a reply to 'ls+' (sts={sts})")
        return False
    rows = prsLs(rpl)

    # STEP 4 - for each unit find out what it supports
    devDta["units"] = {}
    for uid, row in rows.items():
        brd = devDta["lines"].get(lineOf(uid), "")
        swg = None
        lck = None
        if hasSwing(brd):
            sts, rpl = askCmd("query " + uid + " s")
            if sts == 0:
                v = fstVal(rpl)
                swg = None if v in (None, "0") else v  # 0 = no louver control
            elif sts != 1:  # no reply or connection lost: stop here, JSON stays untouched
                dbg.err(f"Unable to check swing of {uid} (sts={sts})")
                return False
        if hasLock(brd):
            sts, rpl = askCmd("lock " + uid)
            if sts == 0:
                lck = fstVal(rpl)
            elif sts != 1:
                dbg.err(f"Unable to check lock of {uid} (sts={sts})")
                return False
        devDta["units"][uid] = mkUnit(row, brd, swg, lck)
    return True

def getDev():  # The "Get Devices" button. Returns True if the JSON was rebuilt. Run it in a worker thread
    if not Drv.conn:
        dbg.err("Get Devices: not connected to the CoolMaster yet")
        return False
    ok = bldData()
    if not ok:
        dbg.err("Get Devices failed. Nothing was changed, press the button again")
        return False
    if devDta["devScale"] and devDta["devScale"] != getScale():
        dbg.err(f"The device shows temperatures in {devDta['devScale']} but the UI setting is {getScale()}")
    with Drv.lck:
        jDat["temp_scale"] = getScale()
        jDat["lines"] = devDta["lines"]
        jDat["units"] = devDta["units"]
        rbldJson()
        svJson()
    dbg.log(f"Get Devices: {len(devDta['units'])} unit(s) on {len(devDta['lines'])} line(s)")
    return True


#####################################################
############### Control Functions ###################
#####################################################
# tgt = "all", a line ("L1") or one unit ("L1.101").
# Every control returns True if the request was added to the list, False if it was refused.

def getUids(kind, name, need=""):  # Function to get the units a target covers (only those with the key 'need')
    uids = []
    with Drv.lck:
        for uid, u in jDat["units"].items():
            if kind == "unit" and uid != name:
                continue
            if kind == "line" and u["line"] != name:
                continue
            if need != "" and need not in u["state"]:
                continue
            uids.append(uid)
    return uids

def ctlChk(tgt, need=""):  # Function to check a control request. Returns (kind, name, uids) or None
    if not Drv.conn:
        dbg.err("Not connected to the CoolMaster. Command cannot be sent.")
        return None
    kind, name = prsTgt(tgt)
    if kind is None:
        return None
    uids = getUids(kind, name, need)
    if len(uids) == 0:
        dbg.err(f"No unit found in {tgt} that supports {need or 'this control'}")
        return None
    return kind, name, uids

def grpLines(kind, name, uids):  # Function to split 'all' into one group per line (for swing and lock)
    if kind != "all":
        return [(kind, name, uids)]
    byLn = {}
    for uid in uids:
        ln = lineOf(uid)
        if ln not in byLn:
            byLn[ln] = []
        byLn[ln].append(uid)
    grp = []
    for ln in byLn:
        grp.append(("line", ln, byLn[ln]))
    return grp

# Power: act = "ON", "OFF" or "TOGGLE"
def pwrCt(tgt, act):
    act = str(act).upper()
    if act not in ("ON", "OFF", "TOGGLE"):
        dbg.err(f"Invalid power action: {act}")
        return False
    chk = ctlChk(tgt)
    if chk is None:
        return False
    kind, name, uids = chk
    if act == "TOGGLE":
        rq = addQue("", "ctl", "tglPwr", uids)  # the command is decided when it is sent
        rq["kind"] = kind
        rq["name"] = name
    else:
        addQue(pwrCmd(act == "ON", kind, name), "ctl", "setPwr", uids, act)
    return True

# Mode: mode = "cool", "heat", "fan", "dry" or "auto"
def modeCt(tgt, mode):
    mode = str(mode).lower()
    if mode not in MODES:
        dbg.err(f"Invalid mode: {mode}")
        return False
    chk = ctlChk(tgt)
    if chk is None:
        return False
    kind, name, uids = chk
    addQue(bldCmd(mode, kind, name), "ctl", "setMode", uids, MODES[mode])
    return True

# Fan speed: spd = "very_low", "low", "medium", "high", "top" or "auto"
def fanCt(tgt, spd):
    spd = str(spd).lower()
    if spd not in FANS:
        dbg.err(f"Invalid fan speed: {spd}")
        return False
    chk = ctlChk(tgt, "fan")
    if chk is None:
        return False
    kind, name, uids = chk
    ltr, shown = FANS[spd]
    addQue(bldCmd("fspeed", kind, name, ltr), "ctl", "setFan", uids, shown)
    return True

# Temperature: increase / decrease by 1
def tmpStep(tgt, dlt):
    chk = ctlChk(tgt)
    if chk is None:
        return False
    kind, name, uids = chk
    addQue(bldCmd("temp", kind, name, "+1" if dlt > 0 else "-1"), "ctl", "shiftTmp", uids, dlt)
    return True

def tmpUp(tgt):
    return tmpStep(tgt, 1)

def tmpDn(tgt):
    return tmpStep(tgt, -1)

# Temperature slider: send an exact whole number (kept between the lowest and highest limit)
def tmpSet(tgt, val):
    try:
        num = int(round(float(val)))
    except (TypeError, ValueError):
        dbg.err(f"Temperature '{val}' is not a number")
        return False
    lo, hi = tmpLim(getScale())
    num = max(lo, min(hi, num))
    chk = ctlChk(tgt)
    if chk is None:
        return False
    kind, name, uids = chk
    addQue(bldCmd("temp", kind, name, str(num)), "ctl", "setTmp", uids, num)
    return True

# Swing: ch = "horizontal", "vertical", "auto", "30", "45", "60" or "stop"
def swgCt(tgt, ch):
    ch = str(ch).lower()
    if ch not in SWINGS:
        dbg.err(f"Invalid swing choice: {ch}")
        return False
    chk = ctlChk(tgt, "swing")
    if chk is None:
        return False
    kind, name, uids = chk
    for gk, gn, gu in grpLines(kind, name, uids):
        addQue(bldCmd("swing", gk, gn, SWINGS[ch]), "ctl", "setSwg", gu, SWINGS[ch])
    return True

# Lock: ch = full_lock, full_unlock, lock_onoff, unlock_onoff, lock_mode, unlock_mode,
#            lock_temp, unlock_temp, lock_on, unlock_on     (only units whose brand supports it)
def lckCt(tgt, ch):
    ch = str(ch).lower()
    if ch not in LOCKS:
        dbg.err(f"Invalid lock choice: {ch}")
        return False
    chk = ctlChk(tgt, "lock")
    if chk is None:
        return False
    kind, name, uids = chk
    txt, opt = LOCKS[ch]
    ok = []
    with Drv.lck:
        for uid in uids:
            if opt in jDat["units"][uid].get("lock_options", []):
                ok.append(uid)
    if len(ok) == 0:
        dbg.err(f"No unit in {tgt} supports '{ch}'")
        return False
    for gk, gn, gu in grpLines(kind, name, ok):
        addQue(bldCmd("lock", gk, gn, txt), "ctl", "setLck", gu)
    return True


#####################################################
################## Start Here #######################
#####################################################

def init(cfg=None):  # Function to initialise the driver: load config.json and apply the UI settings
    ldJson()
    if cfg is not None:
        if not cnfChn(cfg):
            return False
    else:
        if getDeviceIp() == "":
            dbg.err("Initialization failed: enter the CoolMaster IP address in the UI")
            return False
        with Drv.lck:
            jDat["temp_scale"] = getScale()
            svJson()
    dbg.log("CoolAutomation driver initialised")
    return True

if __name__ == "__main__":
    # 1. Set ip to the CoolMaster address when running without a host UI.
    if not init({"ip": "", "temperature_unit": 0}):
        raise SystemExit("Enter the CoolMaster IP address in the UI configuration.")
    # 2. Start the background thread (connect + polling)
    startDrv()
    # 3. Later, from your UI:
    #      getDev()                        <- Get Devices button (run in a worker thread)
    #      pwrCt("L1.101", "ON")           pwrCt("all", "TOGGLE")
    #      modeCt("L1", "cool")            fanCt("all", "high")
    #      tmpUp("L1.101")                 tmpDn("L1.101")        tmpSet("L1", 24)
    #      swgCt("L1.101", "vertical")     lckCt("L1.101", "lock_mode")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        stopDrv()

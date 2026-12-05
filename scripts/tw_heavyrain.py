# -*- coding: utf-8 -*-
"""豪大雨圖資（同人場次天氣儀表板 → 災害天氣 → 豪大雨）
  qpf1h  ：氣象署 F-B0046-001 未來 1 小時雷達定量降雨（全台圖＋縣市／場館圖表）＋官方定量降水預報圖 48 小時 2×2 圖板
           tw-weather.yml 每 10 分鐘呼叫；資料時間沒變就沿用上一版（--prev-dir），輸出 <out>/img/heavyrain/
  models ：00Z／12Z 多模式 7 天 12 小時累積雨量（ECMWF IFS／AIFS、NOAA GFS、DWD ICON、氣象署全球模式網格＋
           Open-Meteo 的 JMA／CMA／UKMO／KMA 場館點位），heavyrain-models.yml 呼叫，輸出到 heavyrain 分支
場館：Apps Script 試算表「場次行程」（環境變數 DASH_SHEET_ID，未設定或讀不到就不畫場館）
金鑰：都不需要；S3 失敗才用 CWA_API_KEY（不會印出）。原始網格不存檔、不 commit。
"""
import argparse, csv, datetime as dt, io, json, math, os, shutil, sys, time, urllib.parse, urllib.request
import concurrent.futures as cf

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.collections import PathCollection, LineCollection
from matplotlib.colors import ListedColormap, BoundaryNorm

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tw_render as R

VERSION = "heavyrain 1.0"
TPE = dt.timezone(dt.timedelta(hours=8))
UTC = dt.timezone.utc
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S3 = "https://cwaopendata.s3.ap-northeast-1.amazonaws.com/"
QPF_B = [1, 2, 6, 10, 15, 20, 30, 40, 50, 70, 90, 110, 130, 150, 200, 300]
QPF_C = ["#c1c1c1", "#99ffff", "#00ccff", "#0099ff", "#0066ff", "#339900", "#33ff00", "#ffff00", "#ffcc00",
         "#ff9900", "#ff0000", "#cc0000", "#990000", "#990099", "#cc00cc", "#ff00ff"]
CMAP = ListedColormap(QPF_C)
NORM = BoundaryNorm(QPF_B + [400], CMAP.N)
EXT = (119.3, 122.2, 21.8, 25.7)
D67_LON, D67_LAT = 0.0081, -0.0019          # 氣象署格點 TWD67 → WGS84
CREDIT = "同人場次天氣儀表板｜台灣同人誌中心"
WD = "一二三四五六日"
_GEO = {}


def log(*a):
    print(*a, flush=True)


def get(url, rng=None, tries=3, timeout=180):
    err = None
    for i in range(tries):
        try:
            rq = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 tw-weather-heavyrain"})
            if rng:
                rq.add_header("Range", "bytes=%d-%d" % rng)
            with urllib.request.urlopen(rq, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            err = e
            time.sleep(3 * (i + 1))
    raise RuntimeError("下載失敗 %s（%s）" % (url.split("?")[0], type(err).__name__))   # 不印查詢字串（可能含金鑰）


def cwa_json(path, did):
    try:
        return json.loads(get(S3 + path).decode("utf-8"))
    except Exception:
        key = os.environ.get("CWA_API_KEY", "").strip()
        if not key:
            raise
        return json.loads(get("https://opendata.cwa.gov.tw/fileapi/v1/opendataapi/%s?Authorization=%s&format=JSON" % (did, key)).decode("utf-8"))


# ------------------------------------------------------------------ 繪圖共用
def geo():
    if not _GEO:
        R.setup_fonts()
        _GEO["towns"], _GEO["lines"] = R.load_geo()
        from PIL import Image
        _GEO["logo"] = np.asarray(Image.open(os.path.join(ROOT, "assets", "logo.png")).convert("RGBA"))
    return _GEO


def basemap(ax, lw=0.5, ext=EXT):
    g = geo()
    ax.set_facecolor(R.SEA)
    ax.add_collection(PathCollection([t["path"] for t in g["towns"].values() if t["path"] is not None],
                                     facecolor=R.LAND, edgecolor="none", zorder=1))
    for kind, w, col in ((2, .15, "#b8b8b8"), (1, .5, "#666666"), (0, .6, "#333333")):
        ax.add_collection(LineCollection([np.asarray(a)[:, :2] for a in g["lines"].get(kind, [])],
                                         lw=w * lw / .5, colors=col, zorder=3))
    ax.set_xlim(ext[0], ext[1]); ax.set_ylim(ext[2], ext[3]); ax.set_aspect(R.ASPECT)
    ax.set_xticks([]); ax.set_yticks([])
    for s in ax.spines.values():
        s.set_linewidth(.5); s.set_color("#888")


def add_logo(fig, h=0.075, pad=0.012):
    W, H = fig.get_size_inches()
    w = h * H / W
    ax = fig.add_axes([1 - w - pad * H / W, pad, w, h])
    ax.imshow(geo()["logo"]); ax.axis("off")


def footer(fig, text):
    fig.text(0.015, 0.012, text, fontsize=7.5, color="#555", va="bottom", ha="left", linespacing=1.5)


def save(fig, odir, name, web_w=1600):
    """300 dpi PNG（下載用）＋ WebP 網頁版（寬 web_w）"""
    from PIL import Image
    os.makedirs(odir, exist_ok=True)
    png = os.path.join(odir, name + ".png")
    fig.savefig(png, dpi=300)
    plt.close(fig)
    im = Image.open(png).convert("RGB")
    if im.width > web_w:
        im = im.resize((web_w, round(im.height * web_w / im.width)), Image.LANCZOS)
    im.save(os.path.join(odir, name + ".webp"), "WEBP", quality=82, method=5)
    return {"png": name + ".png", "webp": name + ".webp"}


def land_mask(lon, lat):
    LON, LAT = np.meshgrid(lon, lat)
    pts = np.column_stack([LON.ravel(), LAT.ravel()])
    land = np.zeros(len(pts), dtype=bool)
    inx = (pts[:, 0] >= EXT[0]) & (pts[:, 0] <= EXT[1]) & (pts[:, 1] >= EXT[2]) & (pts[:, 1] <= EXT[3])
    for t in geo()["towns"].values():
        if t["path"] is None:
            continue
        bb = t["path"].get_extents()
        m = inx & (pts[:, 0] >= bb.x0) & (pts[:, 0] <= bb.x1) & (pts[:, 1] >= bb.y0) & (pts[:, 1] <= bb.y1)
        if m.any():
            ix = np.where(m)[0]
            land[ix[t["path"].contains_points(pts[ix])]] = True
    return land.reshape(LAT.shape)


# ------------------------------------------------------------------ 場館（試算表「場次行程」）
def venues(now=None, limit=8):
    sid = os.environ.get("DASH_SHEET_ID", "").strip()
    if not sid:
        log("ℹ️ 未設定 DASH_SHEET_ID，不畫場館")
        return []
    url = "https://docs.google.com/spreadsheets/d/%s/gviz/tq?tqx=out:csv&sheet=%s" % (sid, urllib.parse.quote("場次行程"))
    try:
        rows = list(csv.DictReader(io.StringIO(get(url, tries=2, timeout=40).decode("utf-8-sig"))))
    except Exception as e:
        log("⚠️ 場次行程讀取失敗：%s" % type(e).__name__)
        return []
    now = (now or dt.datetime.now(TPE)).replace(tzinfo=None)
    out, seen = [], set()
    items = []
    for r in rows:
        try:
            st = dt.datetime.strptime(r["開始時間"][:16], "%Y-%m-%d %H:%M")
            en = dt.datetime.strptime(r["結束時間"][:16], "%Y-%m-%d %H:%M")
            la, lo = float(r["緯度"]), float(r["經度"])
        except Exception:
            continue
        if en >= now and 21 < la < 26.5 and 118 < lo < 122.5:
            items.append((st, r["場館代碼"], r["場館名稱"].replace("花博爭豔館", "花博爭艷館"), la, lo, r.get("活動名稱", "")))
    for st, code, name, la, lo, ev in sorted(items):
        if code in seen:
            continue
        seen.add(code)
        out.append({"code": code, "name": name, "lat": la, "lon": lo, "start": st.strftime("%Y-%m-%d %H:%M"), "event": ev})
        if len(out) >= limit:
            break
    log("場館：%s" % "、".join(v["name"] for v in out))
    return out


# ================================================================== qpf1h（每 10 分鐘）
def qpf_grid(d):
    ds = d["cwaopendata"]["dataset"]
    p = ds["datasetInfo"]["parameterSet"]
    nx, ny = int(p["GridDimensionX"]), int(p["GridDimensionY"])
    v = np.array(ds["contents"]["content"].split(","), dtype=np.float32).reshape(ny, nx)
    v[v < 0] = 0.0                       # -99＝無降雨回波
    return dict(v=v, res=float(p["GridResolution"]), lon0=float(p["StartPointLongitude"]) + D67_LON,
                lat0=float(p["StartPointLatitude"]) + D67_LAT, t=p["DateTime"])


def render_qpf1h(G, ven, odir):
    v, res, lon0, lat0 = G["v"], G["res"], G["lon0"], G["lat0"]
    ny, nx = v.shape
    tt = dt.datetime.fromisoformat(G["t"])
    lons = lon0 + res * np.arange(nx); lats = lat0 + res * np.arange(ny)
    LL = np.stack(np.meshgrid(lons, lats), -1).reshape(-1, 2); flat = v.reshape(-1)
    cty = {}
    for t in geo()["towns"].values():
        if t["path"] is None:
            continue
        bb = t["path"].get_extents()
        m = (LL[:, 0] >= bb.x0) & (LL[:, 0] <= bb.x1) & (LL[:, 1] >= bb.y0) & (LL[:, 1] <= bb.y1)
        ix = np.where(m)[0]
        if len(ix):
            cty.setdefault(t["c"], []).extend(ix[t["path"].contains_points(LL[ix])].tolist())
    rows = sorted(((c, float(flat[ix].max()), float(flat[ix].mean())) for c, ix in cty.items() if ix), key=lambda r: -r[1])

    def nearmax(la, lo, km=5):
        d = np.hypot((LL[:, 0] - lo) * 111 * math.cos(math.radians(la)), (LL[:, 1] - la) * 111)
        a = flat[d <= km]
        return float(a.max()) if len(a) else None
    vn = [(x["name"], nearmax(x["lat"], x["lon"])) for x in ven]

    fig = plt.figure(figsize=(13, 8.6))
    fig.text(.02, .955, "全臺未來 1 小時定量降雨預測", fontsize=22, fontweight="bold", va="center")
    fig.text(.02, .915, "資料時間 %s（台北時間）　預測 %s–%s　格距約 1.4 km　每 10 分鐘更新" % (
        tt.strftime("%m/%d %H:%M"), tt.strftime("%H:%M"), (tt + dt.timedelta(hours=1)).strftime("%H:%M")), fontsize=10.5, color="#444", va="center")
    ax = fig.add_axes([.02, .13, .50, .75]); basemap(ax, lw=.6)
    im = ax.imshow(np.where(v < 1, np.nan, v), origin="lower", cmap=CMAP, norm=NORM, alpha=.9, zorder=2, interpolation="nearest",
                   extent=[lon0 - res / 2, lon0 + res * (nx - .5), lat0 - res / 2, lat0 + res * (ny - .5)])
    for x in ven:
        ax.plot(x["lon"], x["lat"], marker="X", ms=7, mfc="#e01010", mec="white", mew=.8, ls="none", zorder=5)
    if ven:
        ax.text(.02, .02, "×＝近期場館", transform=ax.transAxes, fontsize=8, color="#c00", zorder=6)
    cax = fig.add_axes([.06, .105, .42, .014])
    cb = fig.colorbar(im, cax=cax, orientation="horizontal", ticks=QPF_B)
    cb.ax.tick_params(labelsize=6.5); cb.set_label("預測雨量 mm／1 小時（< 1 mm 不著色）", fontsize=8)
    ax2 = fig.add_axes([.60, .52, .37, .35]); top = rows[:12][::-1]
    ax2.barh([r[0] for r in top], [r[1] for r in top], color="#2b7bd6", height=.62, label="縣市內最大值")
    ax2.scatter([r[2] for r in top], [r[0] for r in top], color="#fff", edgecolor="#123", s=22, zorder=3, label="縣市平均")
    for x0, c in ((40, "#e67e22"), (80, "#c0392b")):
        ax2.axvline(x0, color=c, ls="--", lw=.9)
    ax2.set_xlim(0, max(10, (rows[0][1] if rows else 0) * 1.25))
    ax2.set_title("各縣市未來 1 小時雨量（前 12 名）", fontsize=11, fontweight="bold", loc="left")
    ax2.set_xlabel("mm／1 小時（虛線＝40、80 mm）", fontsize=8); ax2.tick_params(labelsize=8)
    ax2.legend(fontsize=7, loc="lower right", frameon=False)
    for s in ("top", "right"):
        ax2.spines[s].set_visible(False)
    ax3 = fig.add_axes([.60, .20, .37, .19])
    if vn:
        names = [n for n, _ in vn][::-1]; vals = [x for _, x in vn][::-1]
        ax3.barh(names, [x or 0 for x in vals], color="#e8743b", height=.6)
        for i, x in enumerate(vals):
            ax3.text((x or 0) + .1, i, "—" if x is None else "%.1f" % x, va="center", fontsize=8)
        ax3.set_xlim(0, max(10, max((x or 0) for x in vals) * 1.4))
    else:
        ax3.text(.5, .5, "近期沒有場次", ha="center", va="center", transform=ax3.transAxes, fontsize=10, color="#777")
        ax3.set_yticks([])
    ax3.set_title("近期場館周邊 5 km 內最大預測雨量", fontsize=11, fontweight="bold", loc="left")
    ax3.set_xlabel("mm／1 小時", fontsize=8); ax3.tick_params(labelsize=8)
    for s in ("top", "right"):
        ax3.spines[s].set_visible(False)
    footer(fig, "資料來源：中央氣象署（雷達定量降雨預測）。本圖為雷達外推之短時預測，僅供參考，不等同官方警特報；\n"
                "以氣象署最新發布為準。無雷達回波處以 0 mm 計。" + CREDIT)
    add_logo(fig)
    f = save(fig, odir, "qpf1h")
    f.update(t=G["t"], max_mm=round(float(v.max()), 1),
             counties=[{"county": c, "max": round(a, 1), "mean": round(b, 2)} for c, a, b in rows],
             venues=[{"name": n, "max5km": None if x is None else round(x, 1)} for n, x in vn])
    return f


OFFICIAL = [("Forecast/F-C0035-015", "F-C0035-015", "未來 0–12 小時"), ("Forecast/F-C0035-017", "F-C0035-017", "未來 12–24 小時"),
            ("Forecast/F-C0035-023", "F-C0035-023", "未來 24–36 小時"), ("Forecast/F-C0035-024", "F-C0035-024", "未來 36–48 小時")]


def render_official(odir):
    from PIL import Image
    metas = [cwa_json(p + ".json", d) for p, d, _ in OFFICIAL]
    sent = max(m["cwaopendata"].get("Sent", "") for m in metas)
    imgs = []
    for m in metas:
        url = m["cwaopendata"]["Dataset"]["Resource"]["ProductURL"]
        imgs.append(Image.open(io.BytesIO(get(url))).convert("RGBA"))
    fig = plt.figure(figsize=(10.5, 13.2))
    fig.text(.02, .975, "中央氣象署定量降水預報（未來 48 小時）", fontsize=19, fontweight="bold", va="center")
    st = dt.datetime.fromisoformat(sent) if sent else None
    fig.text(.02, .953, ("氣象署更新 %s（台北時間）　" % st.strftime("%m/%d %H:%M") if st else "") + "資料來源：中央氣象署",
             fontsize=10.5, color="#444", va="center")
    gs = fig.add_gridspec(2, 2, left=.03, right=.97, top=.935, bottom=.065, wspace=.04, hspace=.04)
    for i, im in enumerate(imgs):
        a = fig.add_subplot(gs[i // 2, i % 2]); a.imshow(im); a.axis("off")
    footer(fig, "中央氣象署官方定量降水預報圖（每日約 4 次更新），僅涵蓋未來 48 小時；7 天趨勢請見多模式預報。\n" + CREDIT)
    add_logo(fig, .055, pad=.01)
    f = save(fig, odir, "cwa_qpf48", web_w=1400)
    f.update(sent=sent)
    return f


def cmd_qpf1h(a):
    odir = os.path.join(a.out, "img", "heavyrain")
    pdir = os.path.join(a.prev_dir, "img", "heavyrain") if a.prev_dir else None
    os.makedirs(odir, exist_ok=True)
    prev = {}
    if pdir and os.path.exists(os.path.join(pdir, "manifest.json")):
        try:
            prev = json.load(open(os.path.join(pdir, "manifest.json"), encoding="utf-8"))
        except Exception:
            prev = {}

    def reuse(key):
        p = prev.get(key) or {}
        ok = pdir and p.get("png") and all(os.path.exists(os.path.join(pdir, p[k])) for k in ("png", "webp"))
        if ok and os.path.abspath(pdir) != os.path.abspath(odir):
            for k in ("png", "webp"):
                shutil.copy2(os.path.join(pdir, p[k]), os.path.join(odir, p[k]))
        return p if ok else None

    man = {"version": VERSION}
    G = qpf_grid(cwa_json("Forecast/F-B0046-001.json", "F-B0046-001"))
    old = reuse("qpf1h")
    if old and old.get("t") == G["t"] and not a.force:
        log("雷達 QPF %s 沒變，沿用上一版" % G["t"]); man["qpf1h"] = old
    else:
        man["qpf1h"] = render_qpf1h(G, venues(), odir); log("雷達 QPF 已更新 %s" % G["t"])
    try:
        meta = cwa_json(OFFICIAL[0][0] + ".json", OFFICIAL[0][1])
        sent = meta["cwaopendata"].get("Sent", "")
        old = reuse("cwa_qpf48")
        if old and old.get("sent", "") >= sent and not a.force:
            log("官方 QPF 沒變，沿用上一版"); man["cwa_qpf48"] = old
        else:
            man["cwa_qpf48"] = render_official(odir); log("官方 QPF 已更新 %s" % man["cwa_qpf48"]["sent"])
    except Exception as e:
        log("⚠️ 官方 QPF 失敗：%s" % e)
        old = reuse("cwa_qpf48")
        if old:
            man["cwa_qpf48"] = old
    man["generated"] = dt.datetime.now(TPE).isoformat(timespec="seconds")
    json.dump(man, open(os.path.join(odir, "manifest.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as fo:
            fo.write("qpf_t=%s\n" % man["qpf1h"]["t"])


# ================================================================== models（00Z／12Z）
LON = np.arange(116.0, 126.01, 0.25)
LAT = np.arange(20.0, 27.01, 0.25)
STEPS = [12 * k for k in range(1, 15)]
MODELS = [("ECMWF IFS", "ifs"), ("ECMWF AIFS", "aifs"), ("NOAA GFS", "gfs"), ("DWD ICON", "icon"), ("氣象署全球模式", "cwa")]
POINT_MODELS = [("JMA GSM", "jma_gsm"), ("CMA GRAPES", "cma_grapes_global"), ("UKMO 10km", "ukmo_global_deterministic_10km"), ("KMA GDPS", "kma_gdps")]
ATTR = ("資料：中央氣象署、ECMWF（開放資料 CC BY 4.0）、NOAA/NCEP GFS、DWD ICON、Open-Meteo（JMA、CMA、UKMO、KMA）。"
        "各模式原始輸出之 12 小時累積雨量，非官方預報；僅供參考，以氣象署發布為準。\n" + CREDIT)


def _msgs(b):
    import eccodes, tempfile
    with tempfile.NamedTemporaryFile(suffix=".grib2", delete=False) as tf:
        tf.write(b); path = tf.name
    out = []
    try:
        with open(path, "rb") as f:
            while True:
                g = eccodes.codes_grib_new_from_file(f)
                if g is None:
                    break
                out.append(g)
    finally:
        os.remove(path)
    return out


def _regrid(g):
    import eccodes
    from scipy.interpolate import griddata
    la = eccodes.codes_get_array(g, "latitudes"); lo = eccodes.codes_get_array(g, "longitudes")
    v = eccodes.codes_get_values(g); lo = np.where(lo > 180, lo - 360, lo)
    m = (lo > 114) & (lo < 128) & (la > 18) & (la < 29)
    GX, GY = np.meshgrid(LON, LAT)
    return griddata((lo[m], la[m]), v[m], (GX, GY), method="linear")


def _ginfo(g):
    import eccodes
    return {k: eccodes.codes_get(g, k) for k in ("dataDate", "dataTime", "startStep", "endStep")}


def _blocks(cum):
    return np.stack([cum[s] - (cum[s - 12] if s > 12 else 0) for s in STEPS])


def f_ecmwf(run, kind):
    d, h = run.strftime("%Y%m%d"), run.strftime("%H")
    base = "https://data.ecmwf.int/forecasts/%s/%sz/%s/0p25/oper/" % (d, h, "ifs" if kind == "ifs" else "aifs-single")

    def one(s):
        fn = "%s%s0000-%dh-oper-fc" % (d, h, s)
        idx = [json.loads(l) for l in get(base + fn + ".index").decode().splitlines() if l.strip()]
        e = [x for x in idx if x.get("param") == "tp"][0]
        g = _msgs(get(base + fn + ".grib2", (e["_offset"], e["_offset"] + e["_length"] - 1)))[0]
        import eccodes
        unit = eccodes.codes_get(g, "units")
        return s, _regrid(g) * (1000.0 if unit == "m" else 1.0)
    with cf.ThreadPoolExecutor(4) as ex:
        return _blocks(dict(ex.map(one, STEPS)))


def f_gfs(run):
    d, h = run.strftime("%Y%m%d"), run.strftime("%H")

    def one(s):
        q = {"dir": "/gfs.%s/%s/atmos" % (d, h), "file": "gfs.t%sz.pgrb2.0p25.f%03d" % (h, s), "var_APCP": "on",
             "lev_surface": "on", "subregion": "", "leftlon": 112, "rightlon": 130, "toplat": 30, "bottomlat": 16}
        pieces = {}
        for g in _msgs(get("https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl?" + urllib.parse.urlencode(q))):
            i = _ginfo(g)
            pieces[i["endStep"] - i["startStep"]] = _regrid(g)
        if 6 not in pieces:
            raise RuntimeError("GFS f%03d 沒有 6 小時累積" % s)
        return s, pieces[6]
    with cf.ThreadPoolExecutor(3) as ex:
        six = dict(ex.map(one, range(6, 169, 6)))
    return np.stack([six[s - 6] + six[s] for s in STEPS])


def f_icon(run):
    import eccodes
    base = "https://opendata.dwd.de/weather/nwp/v1/m/icon/p/%s/r/" + run.strftime("%Y-%m-%dT%H") + "%%3A00/s/PT%03dH00M.grib2"
    la = eccodes.codes_get_values(_msgs(get(base % ("CLAT", 0)))[0])
    lo = eccodes.codes_get_values(_msgs(get(base % ("CLON", 0)))[0])
    m = (lo > 114) & (lo < 128) & (la > 18) & (la < 29)
    from scipy.interpolate import griddata
    GX, GY = np.meshgrid(LON, LAT)

    def one(s):
        v = eccodes.codes_get_values(_msgs(get(base % ("TOT_PREC", s)))[0])
        return s, griddata((lo[m], la[m]), v[m], (GX, GY), method="linear")
    with cf.ThreadPoolExecutor(4) as ex:
        return _blocks(dict(ex.map(one, STEPS)))


def f_cwa(run):
    import eccodes
    want = (int(run.strftime("%Y%m%d")), int(run.strftime("%H")) * 100)

    def one(s):
        for g in _msgs(get(S3 + "Model/M-A0060-%03d.grb2" % s, timeout=300)):
            if (eccodes.codes_get(g, "discipline"), eccodes.codes_get(g, "parameterCategory"), eccodes.codes_get(g, "parameterNumber")) == (0, 1, 8):
                i = _ginfo(g)
                if i["startStep"] == 0:
                    if (i["dataDate"], i["dataTime"]) != want:
                        raise RuntimeError("氣象署全球模式目前是 %s %04d 起報，不是本輪" % (i["dataDate"], i["dataTime"]))
                    return s, _regrid(g)
        raise RuntimeError("氣象署全球模式 %dh 沒有降水" % s)
    with cf.ThreadPoolExecutor(3) as ex:
        return _blocks(dict(ex.map(one, STEPS)))


def f_points(run, ven):
    out = {}
    if not ven:
        return out
    la = ",".join("%.4f" % v["lat"] for v in ven); lo = ",".join("%.4f" % v["lon"] for v in ven)
    for nm, m in POINT_MODELS:
        try:
            d = json.loads(get("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s&hourly=precipitation&models=%s"
                               "&past_days=1&forecast_days=8&timezone=GMT" % (la, lo, m), timeout=60))
            d = d if isinstance(d, list) else [d]
            res = []
            for x in d:
                t = [dt.datetime.fromisoformat(s).replace(tzinfo=UTC) for s in x["hourly"]["time"]]
                p = x["hourly"]["precipitation"]
                arr = np.full(14, np.nan)
                for k in range(14):
                    a0 = run + dt.timedelta(hours=12 * k)
                    xs = [p[j] for j, tj in enumerate(t) if a0 < tj <= a0 + dt.timedelta(hours=12)]
                    if len(xs) == 12 and all(y is not None for y in xs):
                        arr[k] = sum(xs)
                res.append(arr)
            out[nm] = np.stack(res)
        except Exception as e:
            log("⚠️ Open-Meteo %s 失敗：%s" % (nm, type(e).__name__))
    return out


def blabel(run, k):
    a = (run + dt.timedelta(hours=12 * int(k))).astimezone(TPE)
    return a, a + dt.timedelta(hours=12)


def _draw(ax, v):
    basemap(ax, lw=.35)
    return ax.imshow(np.where(v < 1, np.nan, v), origin="lower", extent=[LON[0] - .125, LON[-1] + .125, LAT[0] - .125, LAT[-1] + .125],
                     cmap=CMAP, norm=NORM, alpha=.9, zorder=2, interpolation="bilinear")


def _cbar(fig, im, rect):
    cax = fig.add_axes(rect)
    cb = fig.colorbar(im, cax=cax, orientation="horizontal", ticks=QPF_B)
    cb.ax.tick_params(labelsize=6.5); cb.set_label("12 小時累積雨量 mm（< 1 mm 不著色）", fontsize=8)


def _lmax(v, land):
    a = v[land]; a = a[np.isfinite(a)]
    return float(a.max()) if len(a) else 0.0


def runtxt(run):
    return "%s 起報（台北 %s）" % (run.strftime("%m/%d %HZ"), run.astimezone(TPE).strftime("%m/%d %H:%M"))


def render_model(run, name, key, V, land, odir):
    fig = plt.figure(figsize=(14, 6.4))
    fig.text(.015, .95, "%s 未來 7 天降雨預報（12 小時累積）" % name, fontsize=20, fontweight="bold", va="center")
    fig.text(.015, .905, "%s　上排＝白天 08–20 時　下排＝夜間 20–翌日 08 時（台北時間）　紅字＝陸地最大值 mm" % runtxt(run),
             fontsize=10, color="#444", va="center")
    gs = fig.add_gridspec(2, 7, left=.02, right=.985, top=.835, bottom=.2, wspace=.04, hspace=.16)
    im = None
    for d in range(7):
        for r in range(2):
            k = 2 * d + r; ax = fig.add_subplot(gs[r, d]); im = _draw(ax, V[k]); a, b = blabel(run, k)
            if r == 0:
                ax.set_title("%s（%s）" % (a.strftime("%m/%d"), WD[a.weekday()]), fontsize=10.5, fontweight="bold")
            ax.text(.03, .03, "%s–%s" % (a.strftime("%H"), b.strftime("%H")), transform=ax.transAxes, fontsize=7.5, color="#333", zorder=6)
            ax.text(.97, .03, "陸地最大 %.0f" % _lmax(V[k], land), transform=ax.transAxes, fontsize=7, color="#b00", ha="right", zorder=6)
    _cbar(fig, im, [.25, .125, .5, .016]); footer(fig, ATTR); add_logo(fig, .085)
    return save(fig, odir, "model_" + key)


def render_compare(run, grids, land, odir):
    fig = plt.figure(figsize=(26, 9.2))
    fig.text(.01, .955, "多模式未來 7 天降雨預報比較（12 小時累積）", fontsize=26, fontweight="bold", va="center")
    fig.text(.01, .91, "%s　每格＝台北時間 12 小時（08–20／20–08）　格內紅字＝該區塊陸地最大值 mm" % runtxt(run), fontsize=13, color="#444", va="center")
    gs = fig.add_gridspec(len(MODELS), 14, left=.075, right=.995, top=.82, bottom=.16, wspace=.02, hspace=.08)
    im = None
    for i, (nm, key) in enumerate(MODELS):
        V = grids.get(key)
        for k in range(14):
            ax = fig.add_subplot(gs[i, k])
            if V is not None:
                im = _draw(ax, V[k])
                ax.text(.97, .03, "%.0f" % _lmax(V[k], land), transform=ax.transAxes, fontsize=7, color="#b00", ha="right", zorder=6)
            else:
                basemap(ax, lw=.35)
                if k == 0:
                    ax.text(.5, .5, "暫無資料", transform=ax.transAxes, ha="center", va="center", fontsize=9, color="#777", zorder=6)
            if i == 0:
                a, b = blabel(run, k)
                ax.set_title("%s\n%s–%s" % (a.strftime("%m/%d"), a.strftime("%H"), b.strftime("%H")), fontsize=9.5, fontweight="bold")
            if k == 0:
                ax.set_ylabel(nm, fontsize=13, fontweight="bold", rotation=0, ha="right", va="center", labelpad=8)
    if im is not None:
        _cbar(fig, im, [.33, .105, .34, .013])
    footer(fig, ATTR); add_logo(fig, .075)
    return save(fig, odir, "compare", web_w=2400)


STY = {"ECMWF IFS": ("#1f4e9c", "-", "o"), "ECMWF AIFS": ("#6a9fe0", "--", "o"), "NOAA GFS": ("#d9534f", "-", "s"),
       "DWD ICON": ("#2e9d4b", "-", "^"), "氣象署全球模式": ("#8e44ad", "-", "D"), "JMA GSM": ("#e08a1e", "--", "v"),
       "CMA GRAPES": ("#7f7f7f", "--", "x"), "UKMO 10km": ("#16a2b8", "--", "P"), "KMA GDPS": ("#b5651d", ":", "*")}


def render_venues(run, grids, pts, ven, odir):
    from scipy.interpolate import RegularGridInterpolator
    n = len(ven); x = np.arange(14)
    fig = plt.figure(figsize=(14, 2.6 + 1.75 * n))
    top = 1 - 1.15 / fig.get_size_inches()[1]
    fig.text(.015, 1 - .35 / fig.get_size_inches()[1], "近期場館未來 7 天降雨預報（12 小時累積）", fontsize=20, fontweight="bold", va="center")
    fig.text(.015, 1 - .65 / fig.get_size_inches()[1], "%s　縱軸＝各模式在場館位置的 12 小時累積雨量（mm）" % runtxt(run), fontsize=10, color="#444", va="center")
    bot = 1.55 / fig.get_size_inches()[1]
    gs = fig.add_gridspec(n, 1, left=.07, right=.985, top=top, bottom=bot, hspace=.4)
    now = dt.datetime.now(UTC); past = sum(1 for k in range(14) if run + dt.timedelta(hours=12 * (k + 1)) <= now)
    missing = set(); axs = []
    for i, v in enumerate(ven):
        ax = fig.add_subplot(gs[i]); axs.append(ax); series = {}
        for nm, key in MODELS:
            if key in grids:
                series[nm] = np.array([float(RegularGridInterpolator((LAT, LON), grids[key][k])((v["lat"], v["lon"]))) for k in range(14)])
        for nm, _ in POINT_MODELS:
            if nm in pts:
                series[nm] = pts[nm][i]
        for nm, y in series.items():
            if np.all(np.isnan(y)):
                missing.add(nm); continue
            c, ls, mk = STY[nm]; ax.plot(x, y, color=c, ls=ls, marker=mk, ms=4, lw=1.5, label=nm)
        arr = np.array([y for y in series.values()]) if series else np.full((1, 14), np.nan)
        with np.errstate(all="ignore"):
            mean = np.nanmean(arr, 0)
        ax.bar(x, np.nan_to_num(mean), color="#000", alpha=.07, width=.8, label="模式平均", zorder=0)
        if past:
            ax.axvspan(-.6, past - .5, color="#999", alpha=.12, lw=0)
        ax.set_title("%s　%s %s" % (v["name"], v["start"][5:10].replace("-", "/"), v["event"][:28]), fontsize=11.5, fontweight="bold", loc="left")
        ax.set_xlim(-.6, 13.6); ax.set_ylim(bottom=0); ax.grid(axis="y", alpha=.25)
        ax.set_ylabel("mm／12 h", fontsize=8); ax.tick_params(labelsize=8)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        ax.set_xticks(x)
        if i == n - 1:
            ax.set_xticklabels(["%s\n%s" % (blabel(run, k)[0].strftime("%m/%d"), "日" if blabel(run, k)[0].hour < 12 else "夜") for k in x], fontsize=7.5)
        else:
            ax.set_xticklabels([])
    h, l = axs[0].get_legend_handles_labels()
    fig.legend(h, l, loc="lower center", ncol=5, fontsize=8.5, frameon=False, bbox_to_anchor=(.5, .75 / fig.get_size_inches()[1]))
    note = "日＝08–20 時、夜＝20–翌日 08 時（台北時間）。灰色底＝已過去的時段。"
    absent = [nm for nm, key in MODELS if key not in grids] + [nm for nm, _ in POINT_MODELS if nm not in pts or nm in missing]
    if absent:
        note += "暫無資料：" + "、".join(absent) + "。"
    part = [nm for nm, _ in POINT_MODELS if nm in pts and nm not in missing and np.isnan(pts[nm]).any()]
    if part:
        note += "預報期較短（後段留白）：" + "、".join(part) + "。"
    fig.text(.07, .55 / fig.get_size_inches()[1], note, fontsize=8, color="#555")
    footer(fig, ATTR); add_logo(fig, .55 / fig.get_size_inches()[1])
    return save(fig, odir, "venues")


def cmd_models(a):
    now = dt.datetime.now(UTC)
    if a.run:
        run = dt.datetime.strptime(a.run, "%Y%m%d%H").replace(tzinfo=UTC)
    else:
        r = now - dt.timedelta(hours=8)
        run = r.replace(hour=0 if r.hour < 12 else 12, minute=0, second=0, microsecond=0)
    log("起報時間 %s" % run.isoformat())
    odir = a.out; os.makedirs(odir, exist_ok=True)
    jobs = {"ifs": lambda: f_ecmwf(run, "ifs"), "aifs": lambda: f_ecmwf(run, "aifs"), "gfs": lambda: f_gfs(run),
            "icon": lambda: f_icon(run), "cwa": lambda: f_cwa(run)}
    grids, status = {}, {}
    with cf.ThreadPoolExecutor(5) as ex:
        futs = {ex.submit(fn): k for k, fn in jobs.items()}
        for fu in cf.as_completed(futs):
            k = futs[fu]
            try:
                V = fu.result()
                if not np.isfinite(V).all() or V.min() < -1:
                    V = np.where(np.isfinite(V), np.maximum(V, 0), np.nan)
                grids[k] = np.maximum(V, 0); status[k] = "ok"; log("✅ %s" % k)
            except Exception as e:
                status[k] = str(e)[:200]; log("⚠️ %s 失敗：%s" % (k, status[k]))
    if len(grids) < 2:
        raise SystemExit("可用模式不足 2 個，不發布")
    ven = venues()
    pts = f_points(run, ven)
    land = land_mask(LON, LAT)
    man = {"version": VERSION, "run": run.strftime("%Y-%m-%dT%H:%MZ"), "generated": dt.datetime.now(TPE).isoformat(timespec="seconds"),
           "status": status, "points": sorted(pts), "models": {}, "venues": [{k: v[k] for k in ("code", "name", "start", "event")} for v in ven]}
    for nm, key in MODELS:
        if key in grids:
            man["models"][key] = dict(render_model(run, nm, key, grids[key], land, odir), name=nm)
    man["compare"] = render_compare(run, grids, land, odir)
    if ven:
        man["venue_chart"] = render_venues(run, grids, pts, ven, odir)
    json.dump(man, open(os.path.join(odir, "manifest.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log("完成：%s" % ", ".join(sorted(os.listdir(odir))))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("qpf1h"); p1.add_argument("--out", required=True); p1.add_argument("--prev-dir"); p1.add_argument("--force", action="store_true")
    p2 = sub.add_parser("models"); p2.add_argument("--out", required=True); p2.add_argument("--run")
    a = ap.parse_args()
    (cmd_qpf1h if a.cmd == "qpf1h" else cmd_models)(a)


if __name__ == "__main__":
    main()

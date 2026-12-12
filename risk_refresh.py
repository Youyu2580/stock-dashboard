#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
risk_refresh.py — 排雷数据自动刷新（在 update.py 之后由 GitHub Actions 每天运行）

自动刷新（客观数据，无判断空间）：
  ① 股权质押   RPT_CSDC_LIST（中登，约每周五更新）
  ② 商誉       RPT_F10_FINANCE_GBALANCE（工商企业）/ BBALANCE（银行）
  ③ 未来12月解禁 RPT_LIFT_STAGE

半自动（公告扫描，机器只报"新增"，人工核实后更新 known_anns.json）：
  ④ 减持 ⑤ 担保 ⑥ 诉讼/仲裁 ⑦ 冻结/司法拍卖 ⑧ 问询/监管/立案/处罚

规则：
  - risk.json 是人工核实基线（2026-10-31 七类排雷），脚本只更新自动字段，
    人工判定（base / guar / litig / freeze 的 level 与 note）原样保留。
  - 新公告（art_code 或 标题 不在 known_anns.json reviewed 里）→ 进 rec['pending']，
    页面显示 🔔N待核，不自动改判定等级。
  - 任一接口失败 → 保留旧值并在 rec['errors'] 里记录，不让整个脚本崩。
"""
import json, io, re, ssl, time, urllib.request, urllib.parse
from datetime import date, timedelta

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126.0',
      'Referer': 'https://data.eastmoney.com/'}

RISK_F = 'risk.json'
DATA_F = 'data.json'
KNOWN_F = 'known_anns.json'

# ETF 底仓：无个股排雷项（商誉/解禁/质押/公告均不适用），跳过自动刷新
ETF_SKIP = {'515180', '159307'}

# 公告关键词桶（与 2026-10-31 人工核查用的口径一致）
KW_BUCKETS = [('reduce', r'减持'), ('guar', r'担保'),
              ('litig', r'诉讼|仲裁'), ('freeze', r'冻结|司法拍卖|拍卖'),
              ('inquiry', r'问询|监管函|关注函|立案|处罚|警示')]

def _get(url, timeout=25):
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA),
                                  timeout=timeout, context=CTX).read().decode('utf-8', 'ignore')

def _rpt(name, filt, cols='ALL', size=30, sort=None, asc=False):
    p = {'reportName': name, 'columns': cols, 'pageSize': str(size),
         'pageNumber': '1', 'source': 'WEB', 'client': 'WEB', 'filter': filt}
    if sort:
        p['sortColumns'] = sort
        p['sortTypes'] = '-1' if not asc else '1'
    try:
        d = json.loads(_get('https://datacenter-web.eastmoney.com/api/data/v1/get?'
                            + urllib.parse.urlencode(p)))
        return (d.get('result') or {}).get('data') or []
    except Exception:
        return []

def secucode(code):
    return '%s.%s' % (code, 'SH' if code[0] == '6' else 'SZ')

# ---------- ① 质押 ----------
def refresh_pledge(code):
    r = _rpt('RPT_CSDC_LIST', '(SECURITY_CODE="%s")' % code,
             'SECURITY_CODE,TRADE_DATE,PLEDGE_RATIO,REPURCHASE_BALANCE,PLEDGE_MARKET_CAP',
             size=2, sort='TRADE_DATE')
    if not r:
        return None
    x = r[0]
    ratio = x.get('PLEDGE_RATIO')
    if ratio is None:
        return None
    ratio = float(ratio)
    lv = 'red' if ratio >= 15 else ('warn' if ratio >= 5 else 'ok')
    return {'ratio': ratio, 'level': lv, 'date': str(x.get('TRADE_DATE'))[:10],
            'cap': round((x.get('PLEDGE_MARKET_CAP') or 0) / 1e4, 2),
            'shares': x.get('REPURCHASE_BALANCE'),
            'src': 'auto',
            'note': '质押 %.2f%%' % ratio if lv == 'ok' else '质押 %.2f%%（≥5%% 关注 / ≥15%% 红灯）' % ratio}

# ---------- ② 商誉 ----------
def refresh_goodwill(code):
    for rpt_name in ('RPT_F10_FINANCE_GBALANCE', 'RPT_F10_FINANCE_BBALANCE'):
        r = _rpt(rpt_name, '(SECUCODE="%s")' % secucode(code),
                 'REPORT_DATE,GOODWILL,TOTAL_EQUITY', size=1, sort='REPORT_DATE')
        if r:
            x = r[0]
            gw, eq = x.get('GOODWILL'), x.get('TOTAL_EQUITY')
            if gw is None:
                return {'ratio': None, 'level': 'na', 'date': str(x.get('REPORT_DATE'))[:10],
                        'yi': 0.0, 'src': 'auto', 'note': '最新报表无商誉项（通常为0）'}
            gw, eq = float(gw), float(eq or 0)
            ratio = (gw / eq * 100) if eq else None
            lv = 'warn' if (ratio or 0) >= 5 else 'ok'
            return {'ratio': round(ratio, 2) if ratio is not None else None,
                    'level': lv, 'date': str(x.get('REPORT_DATE'))[:10],
                    'yi': round(gw / 1e8, 2), 'src': 'auto',
                    'note': ('商誉 %.2f 亿，占净资产 %.2f%%' % (gw / 1e8, ratio))
                            + ('（≥5% 预警）' if lv == 'warn' else '')}
    return None  # 保险/券商取不到 → 保留人工 note

# ---------- ③ 解禁 ----------
def refresh_lift(code):
    today = date.today()
    horizon = today + timedelta(days=365)
    rows = _rpt('RPT_LIFT_STAGE', '(SECURITY_CODE="%s")' % code,
                'FREE_DATE,TOTALSHARES_RATIO,LIFT_MARKET_CAP,FREE_SHARES_TYPE',
                size=100, sort='FREE_DATE')
    if not rows:  # 降序没有 → 尝试升序（解禁可能全在未来）
        rows = _rpt('RPT_LIFT_STAGE', '(SECURITY_CODE="%s")' % code,
                    'FREE_DATE,TOTALSHARES_RATIO,LIFT_MARKET_CAP,FREE_SHARES_TYPE',
                    size=100, sort='FREE_DATE', asc=True)
    fut = []
    for x in rows:
        try:
            d = date.fromisoformat(str(x.get('FREE_DATE'))[:10])
        except Exception:
            continue
        if today <= d <= horizon:
            fut.append(x)
    if not fut:
        return {'n': 0, 'ratio': 0.0, 'level': 'ok', 'next': None,
                'src': 'auto', 'note': '未来12个月无解禁'}
    ratio = sum(float(x.get('TOTALSHARES_RATIO') or 0) for x in fut)
    cap = sum(float(x.get('LIFT_MARKET_CAP') or 0) for x in fut) / 1e8
    nxt = min(str(x.get('FREE_DATE'))[:10] for x in fut)
    lv = 'warn' if ratio >= 1.5 else 'ok'
    return {'n': len(fut), 'ratio': round(ratio, 2), 'cap': round(cap, 2),
            'level': lv, 'next': nxt, 'src': 'auto',
            'note': '未来12个月解禁 %d 笔，占总股本 %.2f%%，市值 %.2f 亿，最近 %s'
                    % (len(fut), ratio, cap, nxt)}

# ---------- ④-⑧ 公告扫描 → pending ----------
def _benign(title):
    """人工核查已定性的良性模式（2026-10-31 结论）：
    定增/可转债的"审核问询函回复"= 正常融资流程，不是监管处罚"""
    if re.search(r'审核问询|募集说明', title) and re.search(r'发行|可转换|可转债', title):
        return True
    return False

def scan_anns(code, known):
    out, total_new = [], 0
    window = (date.today() - timedelta(days=365)).isoformat()
    for pg in (1, 2):
        u = ('https://np-anotice-stock.eastmoney.com/api/security/ann?sr=-1'
             '&page_size=100&page_index=%d&ann_type=A&client_source=web'
             '&stock_list=%s&f_node=0&s_node=0' % (pg, code))
        try:
            d = json.loads(_get(u))
            lst = ((d.get('data') or {}).get('list')) or []
        except Exception:
            lst = []
        for x in lst:
            title = (x.get('title') or '').strip()
            art = x.get('art_code') or ''
            key = '%s|%s' % (code, art) if art else '%s|T|%s' % (code, title)
            nd = str(x.get('notice_date'))[:10]
            if key in known or not title or nd < window or _benign(title):
                continue
            for tag, pat in KW_BUCKETS:
                if re.search(pat, title):
                    out.append({'date': str(x.get('notice_date'))[:10],
                                'title': title[:80], 'art': art, 'bucket': tag})
                    total_new += 1
                    break
        if len(lst) < 100:
            break
        time.sleep(0.15)
    out.sort(key=lambda a: a['date'], reverse=True)
    return {'n': total_new, 'items': out[:8], 'src': 'auto'}

# ---------- ⑨ 财务排雷（资金占用 / 现金流 / 存贷 / 分红 / 应收） ----------
BCOLS = ('REPORT_DATE,MONETARYFUNDS,SHORT_LOAN,LONG_LOAN,BOND_PAYABLE,SHORT_BOND_PAYABLE,'
         'OTHER_RECE,PREPAYMENT,ACCOUNTS_RECE,NOTE_ACCOUNTS_RECE,NOTE_RECE,FINANCE_RECE,'
         'CIP,FIXED_ASSET,TOTAL_ASSETS,TOTAL_EQUITY,GOODWILL')
ICOLS = 'REPORT_DATE,TOTAL_OPERATE_INCOME,OPERATE_COST,PARENT_NETPROFIT,FE_INTEREST_INCOME'
CCOLS = 'REPORT_DATE,NETCASH_OPERATE,SALES_SERVICES,CONSTRUCT_LONG_ASSET'
SEVERE = re.compile('立案|处罚|违规|占用|冻结|拍卖|无法表示|保留意见|会计差错|更正')
FIN_GROUPS = ('银行', '保险', '证券', '金融')


def _f(r, k):
    if not r:
        return None
    v = r.get(k)
    if v in (None, '', 'None', '-'):
        return None
    try:
        return float(str(v).replace(',', ''))
    except Exception:
        return None


def _fy(rows, n=6):
    return [r for r in rows if str(r.get('REPORT_DATE', ''))[5:10] == '12-31'][:n]


def _ar(r):
    if not r:
        return 0.0
    a = _f(r, 'ACCOUNTS_RECE')
    if a is not None:
        return a + (_f(r, 'NOTE_RECE') or 0) + (_f(r, 'FINANCE_RECE') or 0)
    return (_f(r, 'NOTE_ACCOUNTS_RECE') or 0) + (_f(r, 'FINANCE_RECE') or 0)


def _goodwill_block(rows):
    if not rows:
        return None
    x = rows[0]
    gw = _f(x, 'GOODWILL')
    eq = _f(x, 'TOTAL_EQUITY')
    if gw is None:
        return {'ratio': None, 'level': 'na', 'date': str(x.get('REPORT_DATE'))[:10],
                'yi': 0.0, 'src': 'auto', 'note': '最新报表无商誉项（通常为0）'}
    ratio = (gw / eq * 100) if eq else None
    lv = 'warn' if (ratio or 0) >= 5 else 'ok'
    return {'ratio': round(ratio, 2) if ratio is not None else None,
            'level': lv, 'date': str(x.get('REPORT_DATE'))[:10],
            'yi': round(gw / 1e8, 2), 'src': 'auto',
            'note': ('商誉 %.2f 亿，占净资产 %.2f%%' % (gw / 1e8, ratio))
                    + ('（≥5% 关注）' if lv == 'warn' else '')}


def refresh_fin(code, group, payout):
    """返回 {metrics, reasons[(sev,text)], level}；金融股只给 gray 标记。"""
    if any(k in group for k in FIN_GROUPS):
        return {'metrics': {}, 'reasons': [('gray', '金融股：L1 财务指标不适用')], 'level': 'gray'}
    sc = secucode(code)
    b = _fy(_rpt('RPT_F10_FINANCE_GBALANCE', '(SECUCODE="%s")' % sc, BCOLS, size=20))
    inc = _fy(_rpt('RPT_F10_FINANCE_GINCOME', '(SECUCODE="%s")' % sc, ICOLS, size=20))
    cf = _fy(_rpt('RPT_F10_FINANCE_GCASHFLOW', '(SECUCODE="%s")' % sc, CCOLS, size=20))
    if not b or not inc or not cf:
        return {'metrics': {}, 'reasons': [('gray', '财务数据未取到（接口失败）')], 'level': 'gray'}
    b0 = b[0]
    b1 = b[1] if len(b) > 1 else None
    b3 = b[3] if len(b) > 3 else None
    i0 = inc[0]
    c0 = cf[0]
    ta = _f(b0, 'TOTAL_ASSETS') or 0
    cash = _f(b0, 'MONETARYFUNDS') or 0
    debt = sum((_f(b0, k) or 0) for k in
               ('SHORT_LOAN', 'LONG_LOAN', 'BOND_PAYABLE', 'SHORT_BOND_PAYABLE'))
    op = (_f(b0, 'OTHER_RECE') or 0) + (_f(b0, 'PREPAYMENT') or 0)
    op_p = ((_f(b1, 'OTHER_RECE') or 0) + (_f(b1, 'PREPAYMENT') or 0)) if b1 else 0
    ar, arp = _ar(b0), _ar(b1)
    cip, fa = _f(b0, 'CIP') or 0, _f(b0, 'FIXED_ASSET') or 0
    cash_p = (_f(b1, 'MONETARYFUNDS') or 0) if b1 else 0
    np_by = {str(r.get('REPORT_DATE', ''))[:4]: _f(r, 'PARENT_NETPROFIT') for r in inc}
    rev_by = {str(r.get('REPORT_DATE', ''))[:4]: _f(r, 'TOTAL_OPERATE_INCOME') for r in inc}
    cost_by = {str(r.get('REPORT_DATE', ''))[:4]: _f(r, 'OPERATE_COST') for r in inc}
    ii_by = {str(r.get('REPORT_DATE', ''))[:4]: _f(r, 'FE_INTEREST_INCOME') for r in inc}
    cf_by = {str(r.get('REPORT_DATE', ''))[:4]: r for r in cf}
    years = sorted(np_by)
    ly = years[-1] if years else None
    py = years[-2] if len(years) >= 2 else None
    np0 = np_by.get(ly) or 0
    rev0 = rev_by.get(ly) or 0
    revp = rev_by.get(py) or 0
    metrics, reasons = {}, []

    def add(sev, txt):
        reasons.append((sev, txt))

    if ta:
        opr = op / ta * 100
        cash_r = cash / ta * 100
        debt_r = debt / ta * 100
        metrics.update({'op_ta': round(opr, 2), 'cash_ta': round(cash_r, 2),
                        'debt_ta': round(debt_r, 2), 'ar_ta': round(ar / ta * 100, 2),
                        'cip_fa': round(cip / fa * 100, 1) if fa else None})
        if opr >= 10:
            add('red', '资金占用：其他应收+预付/总资产 %.1f%%（≥10%%）' % opr)
        elif opr >= 5:
            add('yellow', '其他应收+预付/总资产 %.1f%%（5-10%%）' % opr)
        if op_p and opr >= 2 and (op / op_p - 1) * 100 >= 100:
            add('yellow', '其他应收+预付同比 +%.0f%%（现值 %.1f%%）' % ((op / op_p - 1) * 100, opr))
        if cash_r >= 20 and debt_r >= 20:
            add('yellow', '存贷双高：现金/总资产 %.1f%%，有息负债/总资产 %.1f%%' % (cash_r, debt_r))
        ii = ii_by.get(ly)
        if ii is not None and (cash + cash_p) > 0:
            ir = ii / ((cash + cash_p) / 2) * 100
            metrics['int_cash'] = round(ir, 2)
            if ir < 1:
                add('gray', '利息收入/货币资金 %.2f%%（多为财务公司/受限，需看明细）' % ir)
        if fa and cip / fa * 100 >= 50:
            add('gray', '在建工程/固定资产 %.0f%%（行业/扩张期，需看转固进度）' % (cip / fa * 100))
        if arp and revp and ar:
            gap = (ar / arp - 1) * 100 - (rev0 / revp - 1) * 100
            metrics['ar_gap'] = round(gap, 1)
            if gap >= 20 and ar / ta * 100 >= 5:
                add('yellow', '应收增速比营收快 %.0f 个百分点（应收/总资产 %.1f%%）' % (gap, ar / ta * 100))

    common = sorted(set(np_by) & set(cf_by))[-3:]
    if len(common) == 3:
        ocf3 = sum((_f(cf_by[y], 'NETCASH_OPERATE') or 0) for y in common)
        np3 = sum((np_by[y] or 0) for y in common)
        if np3 > 0:
            ratio = ocf3 / np3
            metrics['ocf_np3'] = round(ratio, 2)
            if ratio < 0.4:
                add('red', '经营现金流/净利 3 年 %.2f（<0.4）' % ratio)
            elif ratio < 0.7:
                add('yellow', '经营现金流/净利 3 年 %.2f（0.4-0.7）' % ratio)

    if payout is not None:
        metrics['payout'] = round(payout, 1)
        if payout > 150:
            add('red', '分红超利润：payout %.1f%%（>150%%，靠现金储备）' % payout)
        elif payout > 100:
            add('yellow', '分红超利润：payout %.1f%%（单年）' % payout)

    if ly and np0 > 0:
        ocf0 = _f(cf_by.get(ly), 'NETCASH_OPERATE')
        capex0 = _f(cf_by.get(ly), 'CONSTRUCT_LONG_ASSET')
        if ocf0 is not None:
            fcf = ocf0 - (capex0 or 0)
            div_total = (payout or 0) / 100.0 * np0
            debt_delta = None
            if b3:
                ta3 = _f(b3, 'TOTAL_ASSETS')
                d3 = sum((_f(b3, k) or 0) for k in
                         ('SHORT_LOAN', 'LONG_LOAN', 'BOND_PAYABLE', 'SHORT_BOND_PAYABLE'))
                if ta3:
                    debt_delta = (debt / ta * 100) - (d3 / ta3 * 100)
                    metrics['debt_ta_3y'] = round(d3 / ta3 * 100, 2)
            metrics['fcf_yi'] = round(fcf / 1e8, 2)
            metrics['div_yi'] = round(div_total / 1e8, 2)
            if payout is not None and fcf > 0 and div_total > 0:
                dfr = div_total / fcf * 100
                metrics['div_fcf'] = round(dfr, 1)
                if dfr > 100 and (debt_delta or 0) > 3:
                    add('yellow', '分红/自由现金流 %.0f%%，且有息负债率上升 %.1fpp（借钱分红）' % (dfr, debt_delta))
                elif dfr > 120:
                    add('gray', '分红/自由现金流 %.0f%%（现金储备厚则可持续）' % dfr)
            elif div_total > 0:
                strong = debt_delta is not None and debt_delta > 5
                ddt = ('%+.1fpp' % debt_delta) if debt_delta is not None else '无数据'
                add('yellow' if strong else 'gray', '自由现金流为负（%.1f 亿）仍分红 %.1f 亿，有息负债率变化 %s'
                    % (fcf / 1e8, div_total / 1e8, ddt))

    if py and revp and cost_by.get(ly) is not None and cost_by.get(py) is not None:
        gm0 = (rev0 - cost_by[ly]) / rev0 * 100 if rev0 else 0
        gm1 = (revp - cost_by[py]) / revp * 100 if revp else 0
        metrics['gm'] = round(gm0, 1)
        if abs(gm0 - gm1) >= 5:
            add('gray', '毛利率同比变化 %+.1fpp（%.1f%% → %.1f%%）' % (gm0 - gm1, gm1, gm0))

    if rev0:
        sales = _f(c0, 'SALES_SERVICES')
        if sales is not None:
            sr = sales / rev0 * 100
            metrics['sales_ratio'] = round(sr, 1)
            if sr < 90:
                add('gray', '收现比 %.0f%%（<90%%，需看收入结构）' % sr)

    if any(s == 'red' for s, _ in reasons):
        lv = 'red'
    elif any(s == 'yellow' for s, _ in reasons):
        lv = 'yellow'
    else:
        lv = 'green'
    return {'metrics': metrics, 'reasons': reasons, 'level': lv, 'goodwill': _goodwill_block(b)}


def build_risk(rec, group, fin_block):
    """把既有七类 + 财务排雷聚合成红/黄/灰/绿，带理由。"""
    reasons = []

    def add(sev, txt):
        reasons.append((sev, txt))

    pl = rec.get('pledge') or {}
    pr = pl.get('ratio')
    if pr is not None:
        if pl.get('level') == 'red':
            add('red', '质押 %.1f%%（红灯）' % pr)
        elif pl.get('level') == 'warn':
            add('gray', '质押 %.1f%%（5-15%%，记录）' % pr)
    gw = rec.get('goodwill') or {}
    gr = gw.get('ratio')
    if gr is not None:
        if gr >= 30:
            add('red', '商誉/净资产 %.1f%%（≥30%%）' % gr)
        elif gr >= 20:
            add('yellow', '商誉/净资产 %.1f%%（20-30%%，要核实）' % gr)
        elif gr >= 5:
            add('gray', '商誉/净资产 %.1f%%（5-20%%，记录）' % gr)
    lf = rec.get('lift') or {}
    if lf.get('level') == 'red':
        add('red', lf.get('note') or '解禁红灯')
    elif lf.get('level') == 'warn':
        add('gray', lf.get('note') or '解禁关注')
    for k, label in (('guar', '担保'), ('litig', '诉讼/仲裁'), ('freeze', '冻结/拍卖'), ('base', '既有公告/人工项')):
        blk = rec.get(k) or {}
        lv = blk.get('level') or 'ok'
        note = (blk.get('note') or '').strip()
        if lv == 'red':
            add('red', ('%s：red' % label) + ('（%s）' % note if note else ''))
        elif lv == 'warn':
            yellow = bool(SEVERE.search(note))
            if k == 'guar' and '多家子公司资产负债率超过70%' in note:
                yellow = True
            if k == 'base' and '股东减持' in note and '股价近12月-' in note:
                yellow = True
            add('yellow' if yellow else 'gray',
                ('%s：warn' % label) + ('（%s）' % note if note else ''))
    pd = rec.get('pending') or {}
    if pd.get('n'):
        add('gray', '新增公告 %d 条待核' % pd['n'])
    if fin_block:
        for sev, txt in fin_block.get('reasons') or []:
            add(sev, txt)
    order = {'red': 0, 'yellow': 1, 'gray': 2}
    reasons.sort(key=lambda x: order.get(x[0], 9))
    if any(s == 'red' for s, _ in reasons):
        lv = 'red'
    elif any(s == 'yellow' for s, _ in reasons):
        lv = 'yellow'
    elif any(k in group for k in FIN_GROUPS):
        lv = 'gray'
    else:
        lv = 'green'
    return {'level': lv,
            'reasons': [{'sev': s, 'text': t} for s, t in reasons[:12]],
            'top': [t for _, t in reasons[:3]]}


def build_portfolio(risk, data):
    from collections import Counter
    stocks = data.get('stocks') or []
    names = {s['code']: s.get('name', s['code']) for s in stocks}
    counts = {'red': 0, 'yellow': 0, 'gray': 0, 'green': 0}
    red, yellow = [], []
    for s in stocks:
        c = s['code']
        rl = ((risk.get(c) or {}).get('risk') or {}).get('level')
        if rl not in counts:
            continue
        counts[rl] += 1
        if rl == 'red':
            red.append(names[c])
        elif rl == 'yellow':
            yellow.append(names[c])
    dys = sorted([s['dy'] for s in stocks if s.get('dy') is not None])
    med = dys[len(dys) // 2] if dys else None
    grp = Counter(s.get('group', '') for s in stocks)
    top3 = sum(n for _, n in grp.most_common(3))
    return {'counts': counts, 'red': red, 'yellow': yellow,
            'median_dy': med,
            'top3_share': round(top3 / len(stocks) * 100, 1) if stocks else None}


# ---------- 主流程 ----------
def main():
    risk = json.load(io.open(RISK_F, encoding='utf-8'))
    data = json.load(io.open(DATA_F, encoding='utf-8'))
    known = set(json.load(io.open(KNOWN_F, encoding='utf-8')).get('reviewed') or [])

    codes = [s['code'] for s in data['stocks']]
    gmap = {s['code']: s.get('group', '') for s in data['stocks']}
    pmap = {s['code']: s.get('payout') for s in data['stocks']}
    errors = []
    for code in codes:
        rec = risk.get(code)
        if not rec:
            continue
        if code in ETF_SKIP:
            rec['level'] = 'ok'
            rec['tags'] = []
            rec['risk'] = {'level': 'gray',
                           'reasons': [{'sev': 'gray', 'text': 'ETF 底仓：无个股排雷项'}],
                           'top': ['ETF 底仓：无个股排雷项']}
            continue
        try:
            pl = refresh_pledge(code)
            if pl:
                rec['pledge'] = pl
        except Exception as e:
            errors.append('%s pledge %s' % (code, type(e).__name__))
        try:
            rec['lift'] = refresh_lift(code)
        except Exception as e:
            errors.append('%s lift %s' % (code, type(e).__name__))
        try:
            rec['pending'] = scan_anns(code, known)
        except Exception as e:
            errors.append('%s anns %s' % (code, type(e).__name__))
        fin = None
        try:
            fin = refresh_fin(code, gmap.get(code, ''), pmap.get(code))
            rec['fund'] = fin
            if fin.get('goodwill'):
                rec['goodwill'] = fin['goodwill']
        except Exception as e:
            errors.append('%s fin %s' % (code, type(e).__name__))
        if not (fin and fin.get('goodwill')):
            try:
                gw = refresh_goodwill(code)
                if gw:
                    rec['goodwill'] = gw
                else:
                    rec.setdefault('goodwill', {'ratio': None, 'level': 'na', 'src': 'manual',
                                                'note': '保险/券商口径，未取到（2026-10-31 人工核查）'})
            except Exception as e:
                errors.append('%s goodwill %s' % (code, type(e).__name__))
        rec['risk'] = build_risk(rec, gmap.get(code, ''), fin)

        # 汇总：人工字段(base/guar/litig/freeze) + 自动字段(pledge/goodwill/lift)
        def lv(k):
            return (rec.get(k) or {}).get('level') or 'ok'
        levels = [lv('base'), lv('pledge'), lv('goodwill'), lv('lift'),
                  lv('guar'), lv('litig'), lv('freeze')]
        old_level = rec.get('level')
        if 'red' in levels or old_level == 'red':
            new_lv = 'red'
        elif 'warn' in levels or old_level == 'warn':
            new_lv = 'warn'
        else:
            new_lv = 'ok'

        tags = []
        pl, gw2, lf, pd = rec.get('pledge') or {}, rec.get('goodwill') or {}, rec.get('lift') or {}, rec.get('pending') or {}
        if pl.get('level') in ('warn', 'red') and pl.get('ratio') is not None:
            tags.append('质押%.2f%%' % pl['ratio'])
        if gw2.get('level') == 'warn':
            tags.append('商誉%.1f%%' % (gw2.get('ratio') or 0))
        if lf.get('level') == 'warn' and lf.get('next'):
            tags.append('解禁' + lf['next'][:7])
        for k, label in (('guar', '担保'), ('litig', '诉讼'), ('freeze', '冻结')):
            if (rec.get(k) or {}).get('level') in ('warn', 'red'):
                tags.append(label)
        if pd.get('n'):
            tags.append('🔔%d条待核' % pd['n'])
        rec['level'] = new_lv
        rec['tags'] = tags

    risk['_portfolio'] = build_portfolio(risk, data)
    risk['_meta'] = {'refreshed': str(date.today()), 'mode': 'auto+manual',
                     'errors': errors[:20]}
    io.open(RISK_F, 'w', encoding='utf-8').write(
        json.dumps(risk, ensure_ascii=False, indent=1))
    n_pending = sum((risk.get(c, {}).get('pending') or {}).get('n') or 0 for c in codes)
    print('risk.json 刷新完成：%d 只 | 新增待核公告 %d 条 | 接口错误 %d 个'
          % (len(codes), n_pending, len(errors)))
    if errors:
        print('  errors:', errors)

if __name__ == '__main__':
    main()

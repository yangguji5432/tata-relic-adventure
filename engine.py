import json, os, re, subprocess, tempfile, time, math
from dataclasses import dataclass, field
from threading import Event
from pathlib import Path
from PIL import ImageChops, ImageOps, ImageStat
import visual

ROOT=Path(__file__).resolve().parent
DATA=ROOT/'data'
DATA.mkdir(exist_ok=True)
CATALOG=DATA/'catalog.json'
CONFIG=DATA/'settings.json'
OCR_SCRIPT=ROOT/'ocr.ps1'
LAST_DETECTION={}
CURRENT_KIND='unknown'
SESSION=None


INITIAL_CATALOG = {
    '黄金圣甲虫':0, '黄金圣权杖':0, '黑曜猫神像':0, '荷鲁斯之眼':0,
    '璀璨之心':0, '灵蛇宝镯':0, '古代盛装':0, '古代印记石板':0,
    '喵乃伊':0, '守护陶罐':0, '宫廷臭水瓶':0, '神鸟摆件':0,
    '梅看见雕像':0, '神秘草药':0, '陶碗':0, '猫猫头沙漏':0,
    '莎草挂画':0, '古币巧克力':0, '亡灵腌鱼':0, '图坦卡门金面':0,
}

KNOWN = [name for name in INITIAL_CATALOG if not name.startswith('??? #')]

def load(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default

def atomic_save(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp, path)

def ocr(im):
    name = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as f:
            name = f.name
        im.save(name)
        p = subprocess.run(['powershell.exe','-NoLogo','-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',str(OCR_SCRIPT),'-ImagePath',name], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
        if p.returncode:
            raise RuntimeError('Windows OCR 出错：' + p.stderr.decode('utf-8', errors='replace')[-500:])
        data = json.loads(p.stdout.decode('utf-8-sig'))
        return data.get('lines', []) or []
    finally:
        if name:
            try: os.unlink(name)
            except OSError: pass

def compact(s):
    return re.sub(r'\s+', '', s).replace('％','%').replace('＋','+')

def read_chance(lines):
    # A solo player may have one percentage; a visible bonus must be complete.
    for line in lines:
        s = compact(line['text']).replace('O','0').replace('o','0')
        if '胜率' not in s: continue
        m = re.search(r'胜率(\d{1,3})%(?:\+(\d{1,3})%)?', s)
        if m:
            if re.search(r'[+%\d]',s[m.end():]): return None
            a=int(m.group(1)); b=int(m.group(2) or 0)
            if 0 <= a <= 100 and 0 <= b <= 100 and a+b <= 100:
                return a+b
    return None

def should_retreat(chance, threshold):
    return chance <= threshold


def relic_chance_summary(chance, threshold, protected, readings, decision):
    mode = '保护' if protected else '普通'
    rate = '未确认' if chance is None else f'{chance}%'
    samples = ' / '.join(f'{reading}%' for reading in readings) or '无有效读数'
    return f'本次识别胜率：{rate}（读数：{samples}）｜{mode}撤离阈值：≤{threshold}%｜{decision}'

def is_placeholder(name):
    return bool(re.fullmatch(r'\?\?\? #\d+', name))

def ordered_catalog(data):
    # Python's stable sort preserves the earlier displayed order for ties.
    return dict(sorted(data.items(), key=lambda item: (is_placeholder(item[0]), -item[1])))

def promoted_catalog(catalog,name,value):
    if not name or is_placeholder(name) or not isinstance(value,int) or value<=catalog.get(name,0): return None
    updated=dict(catalog)
    if name not in updated:
        vacant=next((key for key in updated if is_placeholder(key)),None)
        if vacant is None: return None
        del updated[vacant]
    updated[name]=value
    return ordered_catalog(updated)

def fill_catalog_slots(data):
    result = dict(data)
    added_name='图坦卡门金面'
    if added_name not in result and (set(KNOWN)-{added_name}).issubset(result):
        vacant=next((key for key,value in result.items() if is_placeholder(key) and value==0),None)
        if vacant is not None:
            del result[vacant]
            result[added_name]=0
        elif len(result)<20: result[added_name]=0
    if set(KNOWN).issubset(result):
        for key in list(result):
            if len(result)<=20: break
            if is_placeholder(key) and result[key]==0: del result[key]
    index = 1
    while len(result) < 20:
        name = f'??? #{index}'
        if name not in result: result[name] = 0
        index += 1
    return result

def parse_catalog_text(text):
    result = {}
    placeholders = 0
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#'): continue
        name,sep,value = line.partition('=')
        name=name.strip(); value=value.strip()
        if name in ('???', '？？？'):
            placeholders += 1
            name = f'??? #{placeholders}'
            if value != '0': raise ValueError('？？？的分数必须为 0：'+line)
        if not sep or not name or not value.isdigit() or name in result:
            raise ValueError('图鉴格式有误或名称重复：'+line)
        result[name] = int(value)
    if len(result) != 20: raise ValueError(f'图鉴需要 20 项，目前有 {len(result)} 项。未解锁的项目请填“？？？=0”。')
    return result

def format_catalog(data):
    lines = []
    for i, (name,value) in enumerate(ordered_catalog(data).items()):
        if i % 4 == 0:
            if i: lines.append('')
            lines.append(f'# 第 {i // 4 + 1} 排（从左到右）')
        lines.append(f'{"？？？" if is_placeholder(name) else name}={value}')
    return '\n'.join(lines) + '\n'

def identify(lines, catalog):
    # Treasure label and value occupy the central band of the obtained-item screen.
    center = [v for v in lines if 850 <= v['y'] <= 1250]
    joined = ''.join(compact(v['text']) for v in lines)
    names = set(KNOWN) | {name for name in catalog if not is_placeholder(name)}
    hits = [name for name in names if name in joined]
    if len(hits) != 1: return None, None
    nums = []
    for v in center:
        if any(name in compact(v['text']) for name in hits): continue
        s = compact(v['text'])
        match=re.fullmatch(r'[^\d]{0,3}(\d{2,7})[^\d]{0,2}',s)
        if match: nums.append(int(match.group(1)))
    return hits[0], nums[0] if len(nums)==1 else None

def read_floor(lines):
    for line in lines:
        if line.get('y',0)>250: continue
        match=re.search(r'探险第(\d{1,3})层',compact(line['text']))
        if match: return int(match.group(1))
    return None

def parse_multiplier(text):
    match=re.fullmatch(r'(\d{1,3})倍[场饧]?',compact(text))
    return (int(match.group(1)) or None) if match else None


def read_multiplier(lines):
    values={parsed for line in lines if (parsed:=parse_multiplier(line['text'])) is not None}
    return values.pop() if len(values)==1 else None

def forward_button_visible(image):
    if image is None: return False
    # Bright green/cyan central round button, excluding the blue fight panel.
    def fraction(box,predicate):
        w,h=image.size
        roi=image.crop(tuple(round(v*(w if i%2==0 else h)) for i,v in enumerate(box))).resize((48,48)).convert('HSV')
        pixels=list(roi.getdata())
        return sum(predicate(*p) for p in pixels)/len(pixels)
    green=fraction((.38,.77,.62,.89),lambda h,s,v: 45<=h<=140 and s>95 and v>150)
    blue=fraction((.68,.72,.91,.89),lambda h,s,v: 125<=h<=175 and s>100 and v>100)
    return green>.36 and blue<.20

def home_signals(lines):
    text=''.join(compact(v['text']) for v in lines)
    signals=[]
    if '图鉴' in text: signals.append('图鉴')
    if '即将获得' in text: signals.append('即将获得')
    if '排名' in text: signals.append('排名')
    # Accept a truncated title, including OCR lines merged with the torch count.
    if re.search(r'遗迹.{0,2}探',text): signals.append('活动标题')
    return signals

def classify(lines, image=None):
    global LAST_DETECTION
    text = ''.join(compact(v['text']) for v in lines)
    # A completed expedition can share the green claim control with a buff.
    if ('探险结束' in text or '总收益' in text) and '收下' in text:
        LAST_DETECTION={'method':'结算文字','score':1.0}
        return 'result'
    visual_kind,score,scores=visual.detect(image)
    LAST_DETECTION={'method':'图像匹配','score':score,'scores':scores}
    if visual_kind!='unknown': return visual_kind
    if scores.get('_ambiguous'):
        LAST_DETECTION['method']='图像状态冲突，等待确认'
        return 'unknown'
    LAST_DETECTION['method']='文字辅助'
    if '撤离' in text and '战斗' in text and '胜率' in text: return 'enemy'
    # The crossed-swords artwork often prevents OCR from reading 战斗.
    # Confirm this page with several independent encounter-specific messages.
    retreat=any(label in text for label in ('撤离','撒离','保住当前全部宝藏'))
    risk='失败' in text and '部分宝' in text
    blocked='挡住' in text and '路' in text
    if '胜率' in text and retreat and (risk or blocked): return 'enemy'
    if '探险结束' in text and '收下' in text: return 'result'
    if ('超越全服' in text and '玩家' in text) or '传说宝藏' in text: return 'treasure'
    if any(buff in text for buff in ('好事成三','点金之触','圣光护体')) or '开心收下' in text: return 'buff'
    if '下一个宝藏' in text and '倍物品' in text: return 'buff'
    if '任意位置继续' in text:
        if any(buff in text for buff in ('好事成三','点金之触','圣光护体')): return 'buff'
        return 'treasure'
    if '去探险' in text: return 'home'
    # Any two independent home labels can confirm the screen. No single label
    # is mandatory; title truncation or a missed button caption is tolerated.
    if len(home_signals(lines))>=2 and read_floor(lines) is None:
        return 'home'
    if '前进' in text and '探险第' in text: return 'forward'
    if read_floor(lines) is not None and not any(word in text for word in ('撤离','战斗','臭臭','点击','结束')) and forward_button_visible(image): return 'forward'
    return 'unknown'

def parse_chance_number(text):
    s=compact(text).replace('O','0').replace('o','0')
    match=re.search(r'(\d{1,3})%(?:\+(\d{1,3})%)?',s)
    if not match or re.search(r'[+%\d]',s[match.end():]): return None
    first=int(match.group(1)); bonus=int(match.group(2) or 0)
    return first+bonus if first<=100 and bonus<=100 and first+bonus<=100 else None

def _crop_ratio(image,box):
    w,h=image.size
    return image.crop(tuple(round(v*(w if i%2==0 else h)) for i,v in enumerate(box)))

def _regional_numbers(image,box,parser,expected=None):
    region=_crop_ratio(image,box)
    region=region.resize((region.width*2,region.height*2))
    results=[]
    for candidate in (ImageOps.grayscale(region).convert('RGB'),region):
        try: lines=ocr(candidate)
        except RuntimeError: continue
        values=[value for line in lines if (value:=parser(line['text'])) is not None]
        if len(values)==1:
            results.append(values[0])
            if expected is not None and values[0]==expected: break
    return results

def observe_game(image):
    global CURRENT_KIND
    try: lines=ocr(image)
    except RuntimeError:
        if visual.detect(image)[0]=='unknown': raise
        lines=[]
    kind=classify(lines,image)
    if kind=='enemy':
        full=read_chance(lines)
        readings=_regional_numbers(image,(.52,.845,.96,.935),parse_chance_number,expected=full)
        if full is not None: readings.append(full)
        # Do not pick a convenient value when the independent reads conflict.
        chance=readings[0] if len(readings)>=2 and len(set(readings))==1 else None
        lines=[line for line in lines if '胜率' not in compact(line['text'])]
        if chance is not None: lines.append({'text':f'我方胜率{chance}%','x':520,'y':1500,'w':300,'h':50})
        LAST_DETECTION['chance_reads']=readings
    if kind=='home':
        full=read_multiplier(lines)
        readings=_regional_numbers(image,(.63,.72,.92,.85),parse_multiplier,expected=full)
        if full is not None: readings.append(full)
        # Do not approve automatic 1× entry on a single full-screen read.
        lines=[line for line in lines if parse_multiplier(line['text']) is None]
        if len(readings)>=2 and len(set(readings))==1:
            lines.append({'text':f'{readings[0]}倍场','x':700,'y':1350,'w':180,'h':50})
        LAST_DETECTION['multiplier_reads']=readings
    CURRENT_KIND=kind
    return kind,lines

def scan_candidates(lines):
    found = {}
    for item in lines:
        s = compact(item['text'])
        names = [n for n in KNOWN if n in s]
        if len(names) != 1: continue
        cx = item['x'] + item['w']/2
        values = []
        for v in lines:
            z = compact(v['text'])
            match = re.fullmatch(r'[^\d]{0,3}(\d{2,7})[^\d]{0,2}',z)
            if match and abs(v['x']+v['w']/2-cx) < 160 and 0 < v['y']-(item['y']+item['h']) < 120:
                values.append((v['y'],int(match.group(1))))
        if values:
            found[names[0]] = min(values)[1]
    return found

def catalog_columns(image):
    # OCR treats all four cards on a row as one sentence. Read columns independently.
    width, height = image.size
    part = width // 4
    return [image.crop((column*part,0,(column+1)*part,height)) for column in range(4)]

def read_catalog_column(column):
    # Run OCR on enlarged colour and grayscale versions. Two agreeing readings
    # reduce, but cannot eliminate, missed digits. Values still need review.
    enlarged=column.resize((column.width*2,column.height*2))
    readings=[]
    for variant in (enlarged, ImageOps.grayscale(enlarged).convert('RGB')):
        lines=ocr(variant)
        scaled=[dict(v, x=v['x']/2, y=v['y']/2, w=v['w']/2, h=v['h']/2) for v in lines]
        readings.append(scan_candidates(scaled))
    return readings

def merge_catalog_readings(catalog, pairs):
    """Use agreeing scan values, including corrections below saved records."""
    result=dict(catalog)
    warnings=[]
    changed=[]
    for first, second in pairs:
        for name in sorted(set(first) | set(second)):
            a,b=first.get(name),second.get(name)
            if a is None or b is None or a != b:
                warnings.append(f'{name} 识别不一致（{a if a is not None else "未识别"} / {b if b is not None else "未识别"}），保留原值')
                continue
            old=result.get(name)
            if old is None:
                vacant=next((key for key in result if is_placeholder(key)),None)
                if vacant is None:
                    warnings.append(f'{name} 未在图鉴中且没有空位，请手动核对')
                    continue
                del result[vacant]
            result[name]=a
            changed.append(name)
    return result, warnings, changed

def confirm_catalog_open(image):
    width,height=image.size
    top=image.crop((0,0,width,round(height*.34)))
    return any('图鉴' in compact(line['text']) for line in ocr(top))


def scan_catalog_pages(hwnd, baseline, stop, emit):
    """Read both views from a known scroll position; do not save anything."""
    if stop.is_set(): return None
    if not confirm_catalog_open(capture(hwnd)):
        if stop.is_set(): return None
        raise RuntimeError('未能确认宝藏图鉴已打开，请打开图鉴后重新扫描。')
    if stop.is_set(): return None
    # One screen-height gesture may not reach the top from a settled bottom.
    for _ in range(2):
        scroll(hwnd,2400)
        if stop.wait(.7): return None
    emit('已回到图鉴顶部，开始读取。')

    confirmed_values={}
    conflicts=set()
    all_warnings=[]
    for page in ('顶部', '底部'):
        if stop.is_set(): return None
        image=capture(hwnd)
        page_values={}
        for column in catalog_columns(image):
            if stop.is_set(): return None
            first, second=read_catalog_column(column)
            for name in sorted(set(first) | set(second)):
                a,b=first.get(name),second.get(name)
                if a is None or b is None or a!=b:
                    all_warnings.append(f'{name} 在{page}双次识别不一致，建议核对。')
                    continue
                if name in page_values and page_values[name]!=a:
                    conflicts.add(name)
                page_values[name]=a
        require_focus(hwnd)
        if stop.is_set(): return None
        new_names=page_values.keys()-confirmed_values.keys()
        disagreements={name for name in page_values.keys() & confirmed_values.keys()
                       if page_values[name]!=confirmed_values[name]}
        conflicts.update(disagreements)
        confirmed_values.update(page_values)
        emit(f'扫描{page}画面：双次识别一致 {len(page_values)} 项，新增 {len(new_names)} 项。')
        if page == '顶部':
            scroll(hwnd,-2400)
            emit('已向下滚动，等待 2 秒让画面回正后扫描底部。')
            if stop.wait(2): return None
        elif not new_names and len(confirmed_values.keys()-conflicts)<20:
            all_warnings.append('底部没有新增条目且图鉴未扫全；请核对图鉴滚动位置和 OCR 结果。')
    for name in sorted(conflicts):
        all_warnings.append(f'{name} 多次读到不同分数，保留原值。')
        confirmed_values.pop(name,None)
    found,warnings,accepted=merge_catalog_readings(baseline,[(confirmed_values,confirmed_values)])
    all_warnings.extend(warnings)
    if len(accepted)<20:
        all_warnings.append(f'本次只确认 {len(accepted)}/20 项；未确认的条目保留原值。')
    for warning in all_warnings: emit('请核对：'+warning)
    return found,all_warnings,set(accepted)

def require_focus(unused=None):
    if SESSION is None: raise RuntimeError('请先连接并绑定游戏。')
    SESSION.guard()

def capture(unused=None):
    require_focus()
    return SESSION.capture_game()

def send_key(unused,key,stop):
    if stop.is_set(): return False
    if key=='space': target=CURRENT_KIND if CURRENT_KIND in ('home','forward','treasure','buff','result') else 'unknown'
    else: target={'a':'retreat','d':'fight','c':'catalog'}[key]
    SESSION.tap(target)
    return not stop.is_set()

def scroll(unused,amount):
    SESSION.swipe_catalog(down=amount<0)

def wait_game(unused,stop,seconds):
    deadline=time.monotonic()+seconds
    while not stop.is_set():
        require_focus()
        remaining=deadline-time.monotonic()
        if remaining<=0:return True
        if stop.wait(min(.15,remaining)):return False
    return False


RETREAT_CONFIRM_SECONDS = 10
RETREAT_EXIT_SCREENS = {'result', 'home'}


def encounter_signature(image):
    """Compare the enemy panel, not the labels already checked by OCR."""
    return _crop_ratio(image, (.18, .24, .82, .67)).convert('RGB').resize((32, 32))


def retreat_button_visible(lines, image):
    if LAST_DETECTION.get('scores', {}).get('retreat', 0) >= .76:
        return True
    width, height = image.size
    for line in lines:
        x, y = line.get('x'), line.get('y')
        if x is None or y is None:
            continue
        cx = (x + line.get('w', 0)/2)/width
        cy = (y + line.get('h', 0)/2)/height
        if .08 <= cx <= .44 and .68 <= cy <= .86 and compact(line['text']) in ('撤离', '撒离'):
            return True
    return False


@dataclass
class PendingRetreat:
    chance: int
    floor: int | None
    signature: object
    readings: tuple
    deadline: float
    retried: bool = False
    same_frames: int = 0
    exit_kind: str | None = None
    different_enemy_seen: bool = False

    def same_encounter(self, image, lines, chance):
        floor = read_floor(lines)
        if (floor is not None and self.floor is not None and floor != self.floor
                or chance is not None and chance != self.chance):
            self.different_enemy_seen = True
        if self.different_enemy_seen or chance != self.chance or floor != self.floor:
            return False
        diff = ImageChops.difference(self.signature, encounter_signature(image))
        return max(ImageStat.Stat(diff).mean) <= 10 and retreat_button_visible(lines, image)


@dataclass
class MultiplierConfirmation:
    multiplier: int
    done: Event=field(default_factory=Event)
    approved: bool=False


class Runner:
    def confirm_multiplier(self, hwnd, multiplier):
        request=MultiplierConfirmation(multiplier)
        self.q.put(('status',f'当前为 {multiplier} 倍场，等待确认；尚未开局。'))
        self.q.put(('confirm_multiplier',request))
        try:
            while not self.stop.is_set():
                if request.done.wait(.15):
                    return request.approved and not self.stop.is_set()
                require_focus(hwnd)
            return False
        finally:
            request.done.set()

    def run_game(self,hwnd,catalog,a,b,continuous,observe):
        protected=False; pending={}; previous=None; repeat=0; last_action=0; unknown_since=None; recorded=False; entered=False
        last_detail=None
        number_unread_since=None
        saw_expedition=False
        unknown_next_space=None
        next_scan=0
        last_treasure_read=None
        last_chance_summary=None
        retreat_pending=None
        approved_multiplier=None
        high_entry_deadline=None

        def report_chance(chance, decision, readings=None):
            nonlocal last_chance_summary
            if readings is None: readings=LAST_DETECTION.get('chance_reads',[])
            summary=relic_chance_summary(chance,b if protected else a,protected,readings,decision)
            if summary!=last_chance_summary:
                self.q.put(('relic_chance',summary))
                last_chance_summary=summary

        self.q.put(('status','仅观察检查中，不发送游戏按键。' if observe else '自动探险运行中；Windows 切换窗口不暂停；F9 可停止。'))
        while not self.stop.is_set():
            remaining=next_scan-time.monotonic()
            if remaining>0 and not wait_game(hwnd,self.stop,remaining): return
            next_scan=time.monotonic()+1
            image=capture(hwnd)
            kind,lines=observe_game(image)
            require_focus(hwnd)
            if self.stop.is_set(): return
            self.q.put(('log',f'识别方式：{LAST_DETECTION.get("method","未知")}，匹配分数 {LAST_DETECTION.get("score",0):.2f}'))
            if kind=='enemy': self.q.put(('log','胜率校对读数：'+str(LAST_DETECTION.get('chance_reads',[]))))
            if kind=='home':
                self.q.put(('log','主页文字辅助标识：'+('、'.join(home_signals(lines)) or '未读取到，参考图像判断')))
                self.q.put(('log','倍率校对读数：'+str(LAST_DETECTION.get('multiplier_reads',[]))))
            self.q.put(('log','识别：'+kind+' | '+' / '.join(compact(x['text']) for x in lines)[:200]))
            frame_chance=read_chance(lines) if kind=='enemy' else None
            multiplier=read_multiplier(lines) if kind=='home' else None
            if approved_multiplier is not None and (kind!='home' or multiplier!=approved_multiplier):
                raise RuntimeError('确认后活动主页或倍率发生变化（或读不清），未点击开局。请核对后重新启动。')
            if high_entry_deadline is not None:
                if kind in ('home','unknown'):
                    last_detail=None; repeat=0
                    if time.monotonic()>=high_entry_deadline:
                        raise RuntimeError('高倍开局后未确认进入探险，已暂停，不重复点击。')
                    continue
                # Only allow the existing two-frame recognition to resume play.
                if (kind, frame_chance) != last_detail and (kind,) != last_detail:
                    if time.monotonic()>=high_entry_deadline:
                        raise RuntimeError('高倍开局后画面仍无法稳定确认，已暂停。')
                else:
                    high_entry_deadline=None
            if retreat_pending is not None:
                # Until the expected exit is observed, do not enter any other
                # action branch, including the generic unknown-screen click.
                state=retreat_pending
                if kind in RETREAT_EXIT_SCREENS and kind==state.exit_kind:
                    label='结算' if kind=='result' else '活动主页'
                    report_chance(state.chance,f'判定：撤离，已确认到达{label}',state.readings)
                    self.q.put(('log',f'撤离确认成功：连续两帧识别为{label}。'))
                    self.q.put(('status','已确认撤离，继续检查活动画面。'))
                    retreat_pending=None
                    last_detail=(kind,multiplier) if kind=='home' else (kind,)
                    repeat=1  # Feed the already confirmed screen to the normal flow.
                else:
                    state.exit_kind=kind if kind in RETREAT_EXIT_SCREENS else None
                    if time.monotonic() >= state.deadline:
                        report_chance(state.chance,'判定：撤离，未确认成功，已暂停',state.readings)
                        raise RuntimeError('未能确认撤离成功；请检查游戏当前画面和「校准点击位置」中的撤离点位。')
                    if not state.retried:
                        state.same_frames=(state.same_frames+1 if kind=='enemy'
                                           and state.same_encounter(image,lines,frame_chance) else 0)
                        if state.same_frames>=2:
                            if not send_key(hwnd,'a',self.stop): return
                            state.retried=True
                            now=time.monotonic()
                            state.deadline=now+RETREAT_CONFIRM_SECONDS
                            next_scan=now+1
                            report_chance(state.chance,'判定：撤离，已补点一次，等待确认',state.readings)
                            self.q.put(('log','同一遇敌画面仍有撤离按钮，已补点一次。'))
                    continue
            if kind=='enemy':
                report_chance(frame_chance,'等待确认，不操作' if frame_chance is None else '等待下一帧确认')
            else:
                last_chance_summary=None
            detail = (kind,frame_chance) if kind=='enemy' else (kind,multiplier) if kind=='home' else (kind,)
            previous_treasure_read=last_treasure_read
            last_treasure_read=identify(lines,catalog) if kind=='treasure' else None
            unread=not observe and ((kind=='enemy' and frame_chance is None) or (kind=='home' and multiplier is None))
            if unread:
                last_detail=None; repeat=0
                if number_unread_since is None: number_unread_since=time.monotonic()
                if time.monotonic()-number_unread_since>15: raise RuntimeError('画面已确认，但胜率或倍率连续读取不一致，已暂停。')
                self.q.put(('log','画面已确认，数字仍需核对，重新读取中。'))
                continue
            number_unread_since=None
            if detail==last_detail: repeat+=1
            else: last_detail=detail; repeat=1
            previous=kind
            if kind=='unknown':
                if unknown_since is None:
                    unknown_since=time.monotonic()
                    unknown_next_space=unknown_since+1
            if repeat<2: continue
            if kind=='unknown':
                if observe:
                    self.q.put(('status','仅观察：当前画面未知，没有后台点击继续。'));return
                now=time.monotonic()
                if now-unknown_since>=60: raise RuntimeError('连续 1 分钟仍无法识别画面，已暂停，不再尝试继续。')
                if now>=unknown_next_space:
                    saw_expedition=True
                    if not send_key(hwnd,'space',self.stop): return
                    finished=time.monotonic()
                    interval=1 if finished-unknown_since<20 else 5
                    unknown_next_space=finished+interval
                    self.q.put(('log',f'未知画面已持续 {int(now-unknown_since)} 秒：后台点击继续，{interval} 秒后仍未知再尝试。'))
                interval=1 if now-unknown_since<20 else 5
                self.q.put(('status',f'未知画面恢复中：{int(now-unknown_since)}/60 秒，当前每隔 {interval} 秒尝试继续；F9 可停止。'))
                continue
            if unknown_since is not None:
                self.q.put(('log','画面已重新确认，停止未知画面继续重试。'))
                unknown_since=None;unknown_next_space=None
            if observe:
                if kind=='enemy': report_chance(frame_chance,'仅观察，不点击')
                label={'home':'活动主页','forward':'准备前进','enemy':'撤离/战斗选择','treasure':'宝藏展示','buff':'增益展示','result':'结算'}.get(kind,kind)
                if kind=='home':
                    label+=f'（{multiplier} 倍场）' if multiplier is not None else '（倍率未确认）'
                self.q.put(('status',f'检查完成：{label}，没有操作。要自动探险请取消“仅观察”。'))
                return
            if kind in ('forward','treasure','enemy','buff','result'): saw_expedition=True
            if not entered and kind in ('forward','treasure','enemy','buff','result'):
                entered=True
                self.q.put(('log','已接续本局；仅在确认图鉴刷新纪录后开启保护模式。'))
            if kind=='home':
                if (recorded or saw_expedition) and not continuous:
                    self.q.put(('status','已回到活动主页，单局模式暂停。')); return
                if multiplier>1 and approved_multiplier is None:
                    self.q.put(('log',f'识别到 {multiplier} 倍场，等待用户确认。'))
                    if not self.confirm_multiplier(hwnd,multiplier):
                        if not self.stop.is_set():
                            self.q.put(('status',f'已取消 {multiplier} 倍开局，没有点击。'))
                            self.q.put(('log',f'已取消 {multiplier} 倍开局。'))
                        return
                    # Approval is for one entry at this specific multiplier.
                    # Read two new consistent frames before actually clicking.
                    approved_multiplier=multiplier
                    last_detail=None; repeat=0
                    continue
                protected=False; pending={}; recorded=False; entered=True; saw_expedition=False
                if not send_key(hwnd,'space',self.stop): return
                if multiplier>1:
                    approved_multiplier=None
                    high_entry_deadline=time.monotonic()+15
                    self.q.put(('status',f'已按 {multiplier} 倍发出开局点击，等待进入探险。'))
                    next_scan=time.monotonic()+1
                self.q.put(('log',f'后台点击进入探险：{multiplier} 倍场。'))
            elif kind=='forward':
                if not send_key(hwnd,'space',self.stop): return
                self.q.put(('log','后台点击前进，继续每秒识别。'))
            elif kind in ('treasure','buff','result'):
                fresh_lines=lines
                if kind=='treasure':
                    name,value=identify(fresh_lines,catalog)
                    if name and value is not None:
                        old=catalog.get(name)
                        pending[name]=max(value,pending.get(name,0))
                        if previous_treasure_read==(name,value):
                            updated=promoted_catalog(catalog,name,value)
                            if updated is not None:
                                atomic_save(CATALOG,updated)
                                catalog.clear();catalog.update(updated)
                                protected=True
                                self.q.put(('catalog_update',updated))
                                self.q.put(('log',f'图鉴已自动保存：{name}，{old if old is not None else 0} → {value}。'))
                                self.q.put(('log','已确认图鉴刷新纪录，本局开启保护模式。'))
                        else:
                            self.q.put(('log','两次宝藏读数不一致，本次不覆盖图鉴，请之后核对。'))
                        self.q.put(('log',f'宝藏：{name} {value}；原图鉴 {old if old is not None else "未知"}；保护模式={protected}。'))
                    else:
                        self.q.put(('log',f'宝藏名称或价值未读清，不触发保护、不刷新图鉴；当前保护模式={protected}。'))
                elif kind=='result': recorded=True
                else: self.q.put(('log','已确认获得增益。'))
                if not send_key(hwnd,'space',self.stop): return
                self.q.put(('log','后台点击收下/继续。'))
            elif kind=='enemy':
                chance=frame_chance
                if chance is None: raise RuntimeError('无法可靠读取胜率，请手动处理。')
                threshold=b if protected else a
                retreat=should_retreat(chance,threshold)
                report_chance(chance,'判定：撤离' if retreat else '判定：战斗')
                mode='保护' if protected else '普通'
                self.q.put(('log',f'胜率 {chance}%，阈值 {threshold}%（{mode}；普通 {a}%，保护 {b}%）：'
                            +('撤离' if retreat else '战斗')))
                if retreat:
                    signature=encounter_signature(image)
                    if not send_key(hwnd,'a',self.stop): return
                    now=time.monotonic()
                    retreat_pending=PendingRetreat(chance,read_floor(lines),signature,
                                                   tuple(LAST_DETECTION.get('chance_reads',())),
                                                   now+RETREAT_CONFIRM_SECONDS)
                    next_scan=now+1
                    report_chance(chance,'判定：撤离，已发出点击，等待画面确认')
                    self.q.put(('log','已发出撤离点击，等待结算或活动主页；不发送继续或战斗。'))
                    self.q.put(('status','已发出撤离点击，正在确认游戏画面；F9 可停止。'))
                else:
                    if not send_key(hwnd,'d',self.stop): return
                    self.q.put(('log','已后台点击战斗，继续每秒识别。'))
            else:
                continue
            last_action=time.monotonic(); previous=None; last_detail=None; repeat=0

#!/usr/bin/env python3
"""
哈福杀 网页对战服务器
浏览器访问 http://本机IP:6969 自动联机对战
游戏逻辑全部在服务器端运行
"""
import json
import struct
import socket
import threading
import random
import os
import sys
import time
import hashlib
import base64

HERE = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(HERE, "index.html")
PORT = 6969

CHARS = [
    {'name': 'Bob',    'title': '坐骑成精', 'hp': 4, 'file': 'img/bob.png'},
    {'name': '同桌',   'title': '四维生物', 'hp': 4, 'file': 'img/david.png'},
    {'name': '来福',   'title': '双角羁绊', 'hp': 4, 'file': 'img/life.png'},
]

CARD_NAMES = {'sha': '杀', 'shan': '闪', 'tao': '桃', 'dtx': '毒拖鞋'}
CARD_EMOJI = {'sha': '⚔', 'shan': '🛡', 'tao': '🍑', 'dtx': '🩴'}
CARD_TYPES = ['sha'] * 14 + ['shan'] * 8 + ['tao'] * 7 + ['dtx']

# ---------- 工具 ----------
def get_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))
        return s.getsockname()[0]
    except Exception:
        return '127.0.0.1'
    finally:
        s.close()

def shuffle(arr):
    a = list(arr)
    for i in range(len(a) - 1, 0, -1):
        j = random.randint(0, i)
        a[i], a[j] = a[j], a[i]
    return a


# ========== WebSocket 帧编解码 ==========
def ws_encode(data):
    """将文本数据编码为 WebSocket 帧"""
    payload = data.encode('utf-8')
    frame = bytearray()
    frame.append(0x81)  # FIN + text opcode
    L = len(payload)
    if L < 126:
        frame.append(L)
    elif L < 65536:
        frame.append(126)
        frame.extend(struct.pack('>H', L))
    else:
        frame.append(127)
        frame.extend(struct.pack('>Q', L))
    frame.extend(payload)
    return bytes(frame)

def ws_decode(buf):
    """从缓冲区解析 WebSocket 帧，返回 (message, consumed_bytes) 或 None"""
    if len(buf) < 2:
        return None
    opcode = buf[0] & 0x0f
    masked = (buf[1] & 0x80) != 0
    payload_len = buf[1] & 0x7f
    offset = 2
    if payload_len == 126:
        if len(buf) < 4:
            return None
        payload_len = struct.unpack('>H', buf[2:4])[0]
        offset = 4
    elif payload_len == 127:
        if len(buf) < 10:
            return None
        payload_len = struct.unpack('>Q', buf[2:10])[0]
        offset = 10
    if masked:
        if len(buf) < offset + 4 + payload_len:
            return None
        mask = buf[offset:offset + 4]
        offset += 4
    else:
        if len(buf) < offset + payload_len:
            return None
    payload = bytearray(buf[offset:offset + payload_len])
    if masked:
        for i in range(len(payload)):
            payload[i] ^= mask[i % 4]
    consumed = offset + payload_len
    if opcode == 8:
        return ('CLOSE', consumed)
    if opcode == 1:
        return (payload.decode('utf-8'), consumed)
    return (None, consumed)


# ========== 对战服务器 ==========
class GameServer:
    """完全在服务端执行游戏逻辑"""

    def __init__(self):
        self.clients = {}       # sid -> {'conn', 'name', 'char', 'hp', 'maxHp', 'hand', 'weapon'}
        self.sid_seq = 0
        self.battle_active = False
        self.turn_sid = None
        self.used_sha = {}      # sid -> bool
        self.rage_mode = {}     # sid -> bool (已激活，下回合生效)
        self.raging = {}        # sid -> bool (本回合无限杀生效中)
        self.deck = []
        self.discard = []

    def new_sid(self):
        self.sid_seq += 1
        return f"s{self.sid_seq}"

    # ---------- 玩家管理 ----------
    def add_client(self, conn, name):
        sid = self.new_sid()
        self.clients[sid] = {'conn': conn, 'name': name, 'char': None,
                             'hp': 0, 'maxHp': 0, 'hand': [], 'weapon': None}
        self.ws_send(sid, {'t': 'welcome', 'sid': sid, 'name': name})
        # 检查是否够两人开战
        active = [s for s, c in self.clients.items() if c['conn'] and c['char'] is None]
        if len(active) >= 2:
            self._try_start()
        return sid

    def remove_client(self, sid):
        if sid not in self.clients:
            return
        try:
            self.clients[sid]['conn'].close()
        except Exception:
            pass
        del self.clients[sid]
        self.battle_active = False
        for s, c in list(self.clients.items()):
            if c['conn']:
                self.ws_send(s, {'t': 'chat', 'msg': '对方已离开'})
                self.ws_send(s, {'t': 'game_over', 'win': True, 'reason': '对方离开'})

    def ws_send(self, sid, obj):
        """通过 WebSocket 发送 JSON 消息"""
        try:
            data = ws_encode(json.dumps(obj, ensure_ascii=False))
            self.clients[sid]['conn'].sendall(data)
        except Exception:
            self.remove_client(sid)

    def broadcast(self, obj, exclude=None):
        for sid in list(self.clients.keys()):
            if sid != exclude and self.clients[sid]['conn']:
                self.ws_send(sid, obj)

    # ---------- 开始对战 ----------
    def _try_start(self):
        sids = [s for s, c in self.clients.items() if c['conn'] and c['char'] is None]
        if len(sids) < 2:
            return
        # 只取前两个
        sids = sids[:2]
        # 随机分配角色
        pool = shuffle(CHARS)
        for sid in sids:
            ch = pool.pop()
            self.clients[sid]['char'] = ch
            self.clients[sid]['hp'] = ch['hp']
            self.clients[sid]['maxHp'] = ch['hp']
            self.clients[sid]['hand'] = []
            self.clients[sid]['weapon'] = None
            self.used_sha[sid] = False
            self.rage_mode[sid] = False
            self.raging[sid] = False
            # 把自己的角色信息发过去
            self.ws_send(sid, {'t': 'char_info', 'char': ch})
        # 告诉对方对方的角色
        self.ws_send(sids[0], {'t': 'opponent_char', 'char': self.clients[sids[1]]['char']})
        self.ws_send(sids[1], {'t': 'opponent_char', 'char': self.clients[sids[0]]['char']})
        # 初始化牌堆
        self.deck = shuffle(CARD_TYPES)
        self.discard = []
        # 各抽4张
        for sid in sids:
            drawn = [self.deck.pop() for _ in range(4)]
            self.clients[sid]['hand'] = drawn
            self.ws_send(sid, {'t': 'hand', 'cards': drawn})
        self.battle_active = True
        # 先手
        self.turn_sid = sids[0]
        self.used_sha[sids[0]] = False
        self.ws_send(sids[0], {'t': 'your_turn', 'msg': '你的回合'})
        self.ws_send(sids[1], {'t': 'opponent_turn'})
        self._update_all()
        self.broadcast({'t': 'chat', 'msg': '⚔ 对战开始！'})

    def _opponent_sid(self, sid):
        for s in self.clients:
            if s != sid and self.clients[s].get('conn'):
                return s
        return None

    # ---------- 状态同步 ----------
    def _update_all(self):
        for sid in list(self.clients.keys()):
            if not self.clients[sid]['conn']:
                continue
            opp = self._opponent_sid(sid)
            if not opp:
                continue
            info = {
                'myHp': self.clients[sid]['hp'],
                'myMaxHp': self.clients[sid]['maxHp'],
                'myWeapon': self.clients[sid]['weapon'],
                'oppHp': self.clients[opp]['hp'],
                'oppMaxHp': self.clients[opp]['maxHp'],
                'oppWeapon': self.clients[opp]['weapon'],
                'oppHandCount': len(self.clients[opp]['hand']),
                'deckCount': len(self.deck) + len(self.discard),
            }
            self.ws_send(sid, {'t': 'status', **info})

    # ---------- 玩家操作 ----------
    def handle_action(self, sid, action):
        if not self.battle_active or sid != self.turn_sid:
            self.ws_send(sid, {'t': 'chat', 'msg': '不是你的回合'})
            return
        p = self.clients[sid]
        act = action.get('a')
        if act == 'use_card':
            idx = action.get('i', -1)
            if idx < 0 or idx >= len(p['hand']):
                return
            card = p['hand'][idx]
            self._use_card(sid, card, idx)
        elif act == 'end_turn':
            self._end_turn(sid)
        elif act == 'discard':
            indices = action.get('indices', [])
            indices.sort(reverse=True)
            for i in indices:
                if 0 <= i < len(p['hand']):
                    self.discard.append(p['hand'].pop(i))
            self._check_four_win(sid)
            self._update_all()

    def _use_card(self, sid, card, idx):
        p = self.clients[sid]
        opp = self._opponent_sid(sid)
        if not opp:
            return

        if card == 'sha':
            if self.used_sha.get(sid) and not self.raging.get(sid):
                self.ws_send(sid, {'t': 'chat', 'msg': '每回合只能使用一次【杀】'})
                return
            p['hand'].pop(idx)
            self.used_sha[sid] = True
            self.discard.append('sha')
            self.broadcast({'t': 'play_card', 'sid': sid, 'card': 'sha'})

            # 对方闪避决策
            op = self.clients[opp]
            shan_idx = op['hand'].index('shan') if 'shan' in op['hand'] else -1
            if shan_idx >= 0 and self._ai_should_dodge(opp):
                op['hand'].pop(shan_idx)
                self.discard.append('shan')
                self.broadcast({'t': 'play_card', 'sid': opp, 'card': 'shan'})
                self.ws_send(sid, {'t': 'chat', 'msg': '对方使用了【闪】'})
                self.ws_send(opp, {'t': 'chat', 'msg': '你使用了【闪】'})
            else:
                op['hp'] -= 1
                self.broadcast({'t': 'damage', 'target': opp, 'amount': 1})
                self.ws_send(sid, {'t': 'chat', 'msg': '造成 1 点伤害！'})
                self.ws_send(opp, {'t': 'chat', 'msg': '受到 1 点伤害！'})
                # 毒拖鞋效果
                if p.get('weapon') == 'dtx' and random.random() < 0.15:
                    op['maxHp'] -= 1
                    if op['hp'] > op['maxHp']:
                        op['hp'] = op['maxHp']
                    self.broadcast({'t': 'dtx_effect', 'target': opp})
                    self.ws_send(sid, {'t': 'chat', 'msg': '☠ 毒拖鞋触发！对方血量上限-1'})
                    self.ws_send(opp, {'t': 'chat', 'msg': '☠ 对方毒拖鞋触发！你的血量上限-1'})

            self._update_all()
            if op['hp'] <= 0:
                self._game_over(sid)
            return

        elif card == 'tao':
            if p['hp'] >= p['maxHp']:
                self.ws_send(sid, {'t': 'chat', 'msg': '血量已满，无法使用【桃】'})
                return
            p['hand'].pop(idx)
            self.discard.append('tao')
            self.broadcast({'t': 'play_card', 'sid': sid, 'card': 'tao'})
            # 来福夺桃
            if self.clients[opp]['char']['name'] == '来福' and random.random() < 0.3:
                self.ws_send(sid, {'t': 'chat', 'msg': '🎵 来福技能发动！【桃】被夺走'})
                self.ws_send(opp, {'t': 'chat', 'msg': '🎵 来福技能发动！夺走了对方的【桃】'})
                op['hand'].append('tao')
                self.discard.pop()
            else:
                # Bob技能（血量>=3时可选择不回复，激活狂牛）
                if p['char']['name'] == 'Bob' and p['hp'] >= 3:
                    self.rage_mode[sid] = True
                    self.ws_send(sid, {'t': 'chat', 'msg': '🐂 Bob 激活狂牛！下回合无限出【杀】'})
                else:
                    p['hp'] += 1
                    self.ws_send(sid, {'t': 'chat', 'msg': '回复了 1 点血量'})
            self._update_all()

        elif card == 'shan':
            self.ws_send(sid, {'t': 'chat', 'msg': '【闪】只能用于闪避对方的攻击'})

        elif card == 'dtx':
            if p.get('weapon'):
                self.ws_send(sid, {'t': 'chat', 'msg': '已装备武器'})
                return
            p['hand'].pop(idx)
            p['weapon'] = 'dtx'
            self.broadcast({'t': 'play_card', 'sid': sid, 'card': 'dtx'})
            self.ws_send(sid, {'t': 'chat', 'msg': '装备了【毒拖鞋】'})
            self._update_all()

    def _ai_should_dodge(self, opp_sid):
        """AI闪避决策"""
        p = self.clients[opp_sid]
        name = p['char']['name']
        if name != '同桌':
            return True
        hp = p['hp']
        if hp == 1:
            return True
        prob = {2: 80, 3: 50}.get(hp, 40)
        return random.randint(1, 100) <= prob

    def _end_turn(self, sid):
        p = self.clients[sid]
        # 手牌上限
        max_hold = p['hp']
        while len(p['hand']) > max_hold:
            self.discard.append(p['hand'].pop())
        self.ws_send(sid, {'t': 'hand', 'cards': p['hand'][:]})
        self.used_sha[sid] = False
        self.raging[sid] = False
        # 切换到对方回合
        self.turn_sid = self._opponent_sid(sid)
        if self.turn_sid:
            self._draw_phase(self.turn_sid)
            self.ws_send(sid, {'t': 'opponent_turn'})
            self.ws_send(self.turn_sid, {'t': 'your_turn', 'msg': '你的回合'})
        self._update_all()

    def _draw_phase(self, sid):
        p = self.clients[sid]
        # Bob 狂牛
        if p['char']['name'] == 'Bob' and self.rage_mode.get(sid):
            self.raging[sid] = True
            self.rage_mode[sid] = False
            self.ws_send(sid, {'t': 'chat', 'msg': '🐂 狂牛激活！本回合可无限出【杀】'})
        # 摸2张
        drawn = []
        for _ in range(2):
            if not self.deck:
                if not self.discard:
                    break
                self.deck = shuffle(self.discard)
                self.discard = []
                self.broadcast({'t': 'chat', 'msg': '牌堆已空，重新洗牌'})
            drawn.append(self.deck.pop())
        p['hand'].extend(drawn)
        self.ws_send(sid, {'t': 'hand_add', 'cards': drawn})
        # 检查四维胜利
        self._check_four_win(sid)

    def _check_four_win(self, sid):
        p = self.clients[sid]
        if p['char']['name'] == '同桌':
            shan_count = sum(1 for c in p['hand'] if c == 'shan')
            if shan_count >= 4:
                self._game_over(sid)

    def _game_over(self, winner_sid):
        self.battle_active = False
        for sid in list(self.clients.keys()):
            if self.clients[sid]['conn']:
                win = (sid == winner_sid)
                self.ws_send(sid, {
                    't': 'game_over',
                    'win': win,
                    'reason': '你击败了对方！' if win else '对方血量归零'
                })
                self.ws_send(sid, {'t': 'chat', 'msg': '🎉 你赢了！' if win else '💀 你输了！'})


# ========== HTTP + WebSocket 处理器 ==========
def load_html():
    """加载 index.html 并注入网页版客户端脚本"""
    with open(HTML_PATH, 'r', encoding='utf-8') as f:
        html = f.read()
    client_script = r"""
<script>
// ===== 网页对战客户端 =====
var wsSid = null, ws = null;
var myChar = null, myHp = 0, myMaxHp = 6, myHand = [], myWeapon = null;
var oppChar = null, oppHp = 0, oppMaxHp = 6, oppHandCount = 0, oppWeapon = null;
var isMyTurn = false, gameOver = false, deckCount = 30;
var CARD_NAMES = {"sha":"杀","shan":"闪","tao":"桃","dtx":"毒拖鞋"};
var CARD_EMOJI = {"sha":"⚔","shan":"🛡","tao":"🍑","dtx":"🩴"};

function wsConnect() {
  ws = new WebSocket('ws://' + location.host + '/ws');
  ws.onmessage = function(e) {
    var msg = JSON.parse(e.data);
    onMsg(msg);
  };
  ws.onclose = function() {
    // 5秒后重连
    setTimeout(wsConnect, 5000);
  };
  ws.onerror = function() { ws.close(); };
}

function sendAction(a) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(a)); }

function onMsg(msg) {
  switch(msg.t) {
    case 'welcome':
      wsSid = msg.sid;
      addLog('✅ 已连接服务器', 'sys');
      break;
    case 'char_info':
      myChar = msg.char;
      myHp = msg.char.hp; myMaxHp = msg.char.hp;
      document.getElementById('myCharName').textContent = msg.char.name;
      document.getElementById('myCharTitle').textContent = msg.char.title;
      document.getElementById('myCharImg').src = msg.char.file;
      addLog('你的角色: ' + msg.char.name, 'me');
      break;
    case 'opponent_char':
      oppChar = msg.char;
      oppHp = msg.char.hp; oppMaxHp = msg.char.hp;
      document.getElementById('aiCharName').textContent = msg.char.name;
      document.getElementById('aiCharTitle').textContent = msg.char.title;
      document.getElementById('aiCharImg').src = msg.char.file;
      addLog('对手角色: ' + msg.char.name, 'ai');
      break;
    case 'hand':
      myHand = msg.cards.slice();
      renderHand();
      updateDisplay();
      break;
    case 'hand_add':
      myHand.push.apply(myHand, msg.cards);
      renderHand();
      updateDisplay();
      break;
    case 'your_turn':
      isMyTurn = true;
      document.getElementById('turnStatus').textContent = '你的回合';
      document.getElementById('turnStatus').style.color = '#3a7ec8';
      document.getElementById('turnStatus').className = 'b-status';
      document.getElementById('btnEndTurn').disabled = false;
      clearCenter();
      showCenterHint('⚔ 你的回合');
      break;
    case 'opponent_turn':
      isMyTurn = false;
      document.getElementById('turnStatus').textContent = '对方回合';
      document.getElementById('turnStatus').style.color = '#c83a3a';
      document.getElementById('btnEndTurn').disabled = true;
      break;
    case 'status':
      myHp = msg.myHp; myMaxHp = msg.myMaxHp; myWeapon = msg.myWeapon;
      oppHp = msg.oppHp; oppMaxHp = msg.oppMaxHp; oppWeapon = msg.oppWeapon;
      oppHandCount = msg.oppHandCount; deckCount = msg.deckCount;
      updateDisplay();
      break;
    case 'play_card':
      var side = (msg.sid === wsSid) ? 'me' : 'ai';
      showCenterCard(msg.card, side);
      addLog((msg.sid === wsSid ? '你' : '对方') + '使用了【' + (CARD_NAMES[msg.card]||msg.card) + '】', msg.sid === wsSid ? 'me' : 'ai');
      break;
    case 'damage':
      var t = msg.target === wsSid ? '你' : '对方';
      showCenterResult('dmg', '- ' + msg.amount + ' 伤 害');
      setTimeout(clearCenter, 1200);
      break;
    case 'dtx_effect':
      var t2 = msg.target === wsSid ? '你' : '对方';
      showCenterResult('dmg', '☠ 毒拖鞋！血量上限-1');
      setTimeout(clearCenter, 1200);
      break;
    case 'chat':
      addLog(msg.msg, 'sys');
      break;
    case 'game_over':
      gameOver = true; isMyTurn = false;
      document.getElementById('btnEndTurn').disabled = true;
      showResult(msg.win);
      break;
  }
}

function useCard(idx) {
  if (!isMyTurn || gameOver) return;
  sendAction({a: 'use_card', i: idx});
}
function endTurn() {
  if (!isMyTurn || gameOver) return;
  sendAction({a: 'end_turn'});
}
function renderHand() {
  var el = document.getElementById('myHand');
  el.innerHTML = '';
  myHand.forEach(function(c, i) {
    var d = document.createElement('div');
    d.className = 'hcard ' + c;
    d.textContent = CARD_EMOJI[c] || '?';
    var l = document.createElement('div'); l.className = 'cl';
    l.textContent = CARD_NAMES[c] || c;
    d.appendChild(l);
    d.onclick = function() { useCard(i); };
    el.appendChild(d);
  });
}
function updateDisplay() {
  // HP
  var m = document.getElementById('myHpDisplay');
  m.innerHTML = '';
  for (var i = 0; i < myMaxHp; i++) {
    var s = document.createElement('span');
    s.className = i < myHp ? 'hf' : 'he';
    s.textContent = '♥'; m.appendChild(s);
  }
  var a = document.getElementById('aiHpDisplay');
  a.innerHTML = '';
  for (var i = 0; i < oppMaxHp; i++) {
    var s = document.createElement('span');
    s.className = i < oppHp ? 'hf' : 'he';
    s.textContent = '♥'; a.appendChild(s);
  }
  // 武器
  var mw = document.getElementById('myWeaponDisplay');
  if (myWeapon) { mw.className = 'weapon-slot equipped'; mw.innerHTML = '\u{1FA74}<div class="cl">装备</div>'; mw.onclick = function() {
    myHand.push('dtx'); renderHand();
    myWeapon = null; updateDisplay();
    addLog('你卸下了【毒拖鞋】', 'me');
  }; } else { mw.className = 'weapon-slot'; mw.innerHTML = '+<div class="htp">武器</div>'; mw.onclick = null; }
  var aw = document.getElementById('aiWeaponDisplay');
  if (oppWeapon) { aw.className = 'weapon-slot equipped'; aw.innerHTML = '\u{1FA74}<div class="cl">装备</div>'; aw.onclick = null; }
  else { aw.className = 'weapon-slot'; aw.innerHTML = '+<div class="htp">武器</div>'; }
  // AI手牌
  var ah = document.getElementById('aiHandArea');
  ah.innerHTML = '';
  for (var i = 0; i < oppHandCount; i++) {
    var b = document.createElement('div'); b.className = 'ai-back'; b.textContent = '?';
    ah.appendChild(b);
  }
  document.getElementById('deckDisplay').textContent = '牌堆 ' + deckCount + ' 张';
}
function addLog(text, type) {
  var log = document.getElementById('battleLog');
  var d = document.createElement('div'); d.className = 'm ' + (type||'sys');
  d.textContent = text; log.appendChild(d); log.scrollTop = log.scrollHeight;
}
function showCenterCard(type, side) {
  clearCenter();
  document.getElementById('bcCard').className = 'bc-card show';
  document.getElementById('bcCard').textContent = CARD_EMOJI[type] || '?';
  document.getElementById('bcLabel').className = 'bc-label show';
  document.getElementById('bcLabel').textContent = CARD_NAMES[type] || type;
  document.getElementById('bcArrow').className = 'bc-arrow show';
  document.getElementById('bcArrow').textContent = side === 'me' ? '▼' : '▲';
}
function showCenterResult(cls, text) {
  var el = document.getElementById('bcResult');
  el.className = 'bc-result show ' + cls;
  el.textContent = text;
}
function showCenterHint(text) {
  clearCenter();
  var h = document.getElementById('bcHint');
  h.textContent = text; h.className = 'bc-hint show';
}
function clearCenter() {
  document.getElementById('bcCard').className = 'bc-card';
  document.getElementById('bcLabel').className = 'bc-label';
  document.getElementById('bcArrow').className = 'bc-arrow';
  document.getElementById('bcResult').className = 'bc-result';
  document.getElementById('bcHint').className = 'bc-hint';
}
function showResult(win) {
  var o = document.createElement('div'); o.className = 'overlay';
  o.innerHTML = '<div class="bx"><h2 class="'+(win?'wn':'ls')+'">'+(win?'\u{1F389} 胜 利':'💀 败 北')+'</h2><p>'+(win?'你击败了对方！':'你被击败了……')+'</p></div>';
  document.getElementById('app').appendChild(o);
}

// 自动连接
wsConnect();

// 替换界面 —— 显示加载，等服务器发来角色信息
document.addEventListener('DOMContentLoaded', function() {
  document.getElementById('titleScreen').style.display = 'none';
  document.getElementById('selectPhase').style.display = 'none';
  document.getElementById('battlePhase').style.display = 'flex';
  addLog('🌐 网页对战模式 · 连接服务器中...', 'sys');
});
</script>
"""
    if '</body>' in html:
        html = html.replace('</body>', client_script + '\n</body>')
    else:
        html += client_script
    return html


class WebHandler:
    """HTTP + WebSocket 处理器"""

    def __init__(self, game_server):
        self.server = game_server
        self.page = load_html()

    def handle(self, conn, addr):
        try:
            data = conn.recv(65536)
            if not data:
                return
            req = data.decode('utf-8', 'latin-1')
            if req.startswith('GET /ws '):
                self._handle_ws(conn, req)
            else:
                self._handle_http(conn, req)
        except Exception:
            pass

    def _handle_http(self, conn, req):
        path = req.split(' ')[1] if ' ' in req else '/'
        if path == '/':
            body = self.page.encode('utf-8')
            resp = (
                'HTTP/1.1 200 OK\r\n'
                'Content-Type: text/html; charset=utf-8\r\n'
                'Content-Length: ' + str(len(body)) + '\r\n'
                'Connection: close\r\n'
                '\r\n'
            )
            conn.sendall(resp.encode('latin-1') + body)
        else:
            # 静态文件（img/*.png 等）
            file_path = os.path.join(HERE, path.lstrip('/'))
            if os.path.isfile(file_path):
                ext = os.path.splitext(file_path)[1].lower()
                ct = {
                    '.png': 'image/png', '.jpg': 'image/jpeg',
                    '.jpeg': 'image/jpeg', '.gif': 'image/gif',
                    '.css': 'text/css', '.js': 'application/javascript',
                    '.ico': 'image/x-icon',
                }.get(ext, 'application/octet-stream')
                with open(file_path, 'rb') as f:
                    body = f.read()
                resp = (
                    'HTTP/1.1 200 OK\r\n'
                    'Content-Type: ' + ct + '\r\n'
                    'Content-Length: ' + str(len(body)) + '\r\n'
                    'Connection: close\r\n'
                    '\r\n'
                )
                conn.sendall(resp.encode('latin-1') + body)
            else:
                conn.sendall(b'HTTP/1.1 404 Not Found\r\n\r\n')

    def _handle_ws(self, conn, req):
        """WebSocket 握手 + 消息循环"""
        key = ''
        for line in req.split('\r\n'):
            if line.lower().startswith('sec-websocket-key:'):
                key = line.split(':', 1)[1].strip()
                break
        if not key:
            conn.close()
            return
        accept = base64.b64encode(
            hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()
        ).decode()
        resp = (
            'HTTP/1.1 101 Switching Protocols\r\n'
            'Upgrade: websocket\r\n'
            'Connection: Upgrade\r\n'
            'Sec-WebSocket-Accept: ' + accept + '\r\n'
            '\r\n'
        )
        conn.sendall(resp.encode('latin-1'))

        # 注册到游戏服务器
        sid = self.server.add_client(conn, '网页玩家#' + str(random.randint(100, 999)))

        # 接收消息循环
        buf = b''
        conn.settimeout(None)
        try:
            while True:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while True:
                    result = ws_decode(buf)
                    if result is None:
                        break
                    msg_text, consumed = result
                    buf = buf[consumed:]
                    if msg_text == 'CLOSE':
                        return
                    if msg_text is not None:
                        try:
                            msg = json.loads(msg_text)
                            self.server.handle_action(sid, msg)
                        except json.JSONDecodeError:
                            pass
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            self.server.remove_client(sid)


# ===== 启动 =====
def main():
    ip = get_ip()
    game_server = GameServer()
    handler = WebHandler(game_server)

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('0.0.0.0', PORT))
    sock.listen(10)

    print(f"🌐 哈福杀网页对战服务器启动")
    print(f"📡 本机IP: {ip}")
    print(f"🔗 浏览器访问: http://{ip}:{PORT}")
    print(f"   (同一台电脑用 http://127.0.0.1:{PORT})")
    print(f"   两个浏览器标签打开即自动配对开始对战")
    print(f"   Ctrl+C 停止服务器")

    try:
        while True:
            conn, addr = sock.accept()
            threading.Thread(target=handler.handle, args=(conn, addr), daemon=True).start()
    except KeyboardInterrupt:
        print("\n服务器已停止")
    finally:
        sock.close()


if __name__ == '__main__':
    main()
// 测试执行器：只解释执行服务端下发的 plan，不做判定、不碰 DOM。
//
// v3 的一步 = do[] + wait[]：
//   do[]   要发什么（source / frame / interval）
//   wait[] 要等什么（reply_to 等应答 / action 等主动上报 / expect 缺席 / count 次数）
//
// io = { sendFrame(frame, step), messageTotal(),
//        waitConf(matcher, timeoutMs, onTimeoutPolicy, sinceSeq) -> {ok, stopped?, ts, seq},
//        waitRequest(matcher, timeoutMs, onTimeoutPolicy, sinceSeq) -> {ok, stopped?, ts, seq},
//        findConf(matcher, sinceSeq) / findRequest(matcher, sinceSeq) -> {seq, ts} | null,
//        sleep(ms), now(), isRunning?() }
// sinceSeq：只匹配序号大于它的新报文；wait 从上一条已匹配序号往后找。
// hooks = { onStepState(no, state, detail), onResult(result), onAudit(event),
//           onTimeout(no, source, policy, elapsedMs), onStatePersist(snapshot) }
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.TestRunner = factory();
})(typeof window !== 'undefined' ? window : globalThis, function () {
  'use strict';

  const DEFAULT_HOOKS = {
    onStepState: function () {},
    onResult: function () {},
    onAudit: function () {},
    onTimeout: function () {},
    onStatePersist: function () {},
    onEvent: function () {},       // 收尾等非步骤事件
  };

  const CLEANUP_TIMEOUT_MS = 5000;  // 单条收尾报文等应答的上限
  const ABSENT_POLL_MS = 200;       // 缺席断言轮询间隔

  function effectiveTimeout(t, hardCapMs) {
    if (t == null) return {ms: hardCapMs, cap: true};
    return {ms: Math.max(0, Number(t)) * 1000, cap: false};
  }

  function frameAction(frame) {
    const m = String(frame || '').match(/^\s*\[\s*2\s*,\s*"[^"]*"\s*,\s*"([^"]+)"/);
    return m ? m[1] : '';
  }

  async function runWait(w, actions, anchors, stepAnchor, plan, io,
                        hardCapMs, capByBudget, startMs, now, sleep, isRunning) {
    const replyTo = w.reply_to;
    let timeout = w.timeout;
    if (timeout == null && replyTo != null) timeout = plan.conf_timeout;
    const t = effectiveTimeout(timeout, hardCapMs);
    const timeoutMs = capByBudget(t.ms);
    const deadline = startMs + timeoutMs;
    const policy = w.on_timeout || 'fail';
    const expect = w.expect || 'present';
    const count = Math.max(1, Number(w.count) || 1);

    let action, matcher, label, anchor, waitFn, findFn;
    if (replyTo != null) {
      const idx = Number(replyTo);
      action = frameAction((actions[idx] || {}).frame);
      anchor = Math.max(stepAnchor, anchors[idx] != null ? anchors[idx] : 0);
      matcher = {action: action, match: w.match || {}};
      label = action ? ('应答 ' + action) : '应答';
      waitFn = (m, tms, p, s) => io.waitConf(m, tms, p, s);
      findFn = io.findConf ? ((m, s) => io.findConf(m, s)) : null;
    } else {
      action = w.action || '';
      anchor = stepAnchor;
      matcher = {action: action, match: w.match || {}};
      label = action || '上报';
      waitFn = (m, tms, p, s) => io.waitRequest(m, tms, p, s);
      findFn = io.findRequest ? ((m, s) => io.findRequest(m, s)) : null;
    }

    const base = {policy: policy, cap: t.cap, label: label, elapsed_ms: timeoutMs};

    // 缺席断言：窗口内出现即失败，窗口走完才算通过
    if (expect === 'absent') {
      while (true) {
        if (!isRunning()) return Object.assign({}, base, {ok: false, stopped: true, reason: '已停止'});
        const hit = findFn ? await findFn(matcher, anchor) : null;
        if (hit) {
          return Object.assign({}, base, {
            ok: false, mismatch: false, seq: hit.seq, ts: hit.ts,
            reason: '不应出现 ' + label + '，但窗口内收到了',
          });
        }
        const remaining = deadline - now();
        if (remaining <= 0) return Object.assign({}, base, {ok: true, absent: true, seq: null, ts: null});
        await sleep(Math.min(ABSENT_POLL_MS, remaining));
      }
    }

    let seq = anchor, ts = null;
    for (let k = 0; k < count; k++) {
      const remaining = deadline - now();
      if (remaining <= 0) {
        return Object.assign({}, base, {ok: false, reason: '等待 ' + label + ' 超时', seq: seq, ts: ts});
      }
      const r = await waitFn(matcher, remaining, policy, seq);
      if (!(r && r.ok)) {
        return Object.assign({}, base, {
          ok: false,
          stopped: !!(r && r.stopped),
          mismatch: !!(r && r.mismatch),
          reason: (r && r.mismatch) ? '应答内容不符' : ('等待 ' + label + ' 超时'),
          seq: seq, ts: ts,
        });
      }
      if (r.seq != null) seq = Math.max(seq, Number(r.seq));
      if (r.ts != null) ts = Number(r.ts);
    }
    return Object.assign({}, base, {ok: true, seq: seq, ts: ts, reason: ''});
  }

  async function executePlan(plan, io, hooks) {
    const h = Object.assign({}, DEFAULT_HOOKS, hooks || {});
    const steps = (plan && plan.steps) || [];
    const now = io.now || Date.now;
    const sleep = io.sleep || (ms => new Promise(r => setTimeout(r, ms)));
    const isRunning = io.isRunning || (() => true);
    const hardCapMs = Math.max(1, Number((plan && plan.hard_cap_seconds) || 300)) * 1000;
    const budgetMs = plan && plan.budget_seconds != null ? Number(plan.budget_seconds) * 1000 : null;
    const startedAt = now();

    const audit = [];
    const observations = [];
    const states = {};
    let lastAnchorAt = null;
    let cursorSeq = 0;      // 上一条已匹配报文序号：wait 从这里往后找
    let failedCount = 0;
    let aborted = false;
    let abortReason = '';

    const budgetLeft = () => (budgetMs == null ? null : budgetMs - (now() - startedAt));
    const capByBudget = ms => {
      const left = budgetLeft();
      return left == null ? ms : Math.max(0, Math.min(ms, left));
    };
    const budgetOut = () => {
      const left = budgetLeft();
      return left != null && left <= 0;
    };
    const emit = (no, state, detail) => {
      states[no] = state;
      h.onStepState(no, state, detail || null);
      h.onStatePersist({step_no: no, state: state});
    };

    for (let i = 0; i < steps.length; i++) {
      if (!isRunning()) { aborted = true; abortReason = '已停止'; break; }
      const left = budgetLeft();
      if (left != null && left <= 0) { aborted = true; abortReason = '用例全局预算超时'; break; }

      const s = steps[i];
      const no = s.no || i + 1;
      const actions = s.do || [];
      const waits = s.wait || [];
      const stepAnchor = cursorSeq;

      // 无报文、无等待：观察/等待类按用例时长
      if (!actions.length && !waits.length) {
        emit(no, 'waiting', {phase: 'observe', manual: s.manual || '', timeout_ms: 0});
        const needWait = /等待|观察|等\s*\d+/.test(s.text || '');
        await sleep(capByBudget(needWait ? Math.max(1, Number(plan.wait_seconds || 3)) * 1000 : 300));
        lastAnchorAt = now();
        observations.push({step: no, ok: true, reason: '', stage: s.stage, kind: 'observe'});
        emit(no, 'done');
        continue;
      }

      let ok = true;
      let reason = '';
      let policy = 'fail';
      let outOfBudget = false;
      let stopped = false;
      const anchors = [];

      // ---------- do ----------
      for (let ai = 0; ai < actions.length; ai++) {
        const act = actions[ai] || {};
        const interval = act.interval || {};
        if (Number(interval.seconds) > 0) {
          let waitMs = Number(interval.seconds) * 1000;
          if (interval.mode === 'dynamic' && lastAnchorAt != null) {
            waitMs = Math.max(0, lastAnchorAt + waitMs - now());
          }
          emit(no, 'sending', {phase: 'interval', wait_ms: waitMs, interval: interval, index: ai});
          await sleep(capByBudget(waitMs));
          if (!isRunning()) { aborted = true; abortReason = '已停止'; break; }
        }
        anchors.push(await io.messageTotal());
        emit(no, 'sending', {phase: 'send', index: ai});
        try {
          await io.sendFrame(act.frame || '', s);
        } catch (e) {
          ok = false;
          reason = '发送失败：' + ((e && e.message) || e);
          break;
        }
      }
      if (!isRunning()) { aborted = true; abortReason = '已停止'; break; }

      // ---------- wait ----------
      const waitStart = now();
      const hits = {};
      if (ok) {
        for (let wi = 0; wi < waits.length; wi++) {
          const w = waits[wi] || {};
          let tms = w.timeout;
          if (tms == null && w.reply_to != null) tms = plan.conf_timeout;
          emit(no, 'waiting', {
            wait: w.action || (w.reply_to != null ? '应答' : ''),
            timeout_ms: capByBudget(effectiveTimeout(tms, hardCapMs).ms),
            manual: s.manual || '', index: wi,
          });
          const r = await runWait(w, actions, anchors, stepAnchor, plan, io,
                                  hardCapMs, capByBudget, waitStart, now, sleep, isRunning);
          hits[wi] = r;
          if (!r.ok) {
            ok = false;
            policy = r.policy || 'fail';
            reason = r.reason || '等待失败';
            stopped = !!r.stopped;
            h.onTimeout(no, r.label || '', policy, r.elapsed_ms || 0);
            if (r.cap && !stopped) {
              const ev = {type: 'hard_cap', step: no, source: r.label, wait: wi};
              audit.push(ev);
              h.onAudit(ev);
            }
            outOfBudget = budgetOut();
            break;
          }
        }
      }

      // ---------- 顺序约束 ----------
      if (ok && Array.isArray(s.order) && s.order.length) {
        const seqs = [];
        for (const pos of s.order) {
          const seq = (hits[Number(pos)] || {}).seq;
          if (seq == null) { ok = false; reason = 'order 引用的 wait[' + pos + '] 没有命中报文'; break; }
          seqs.push(Number(seq));
        }
        if (ok) {
          for (let k = 1; k < seqs.length; k++) {
            if (seqs[k] <= seqs[k - 1]) { ok = false; reason = '报文顺序与 order 不符'; break; }
          }
        }
      }

      if (ok) {
        const matched = Object.values(hits).map(r => r.seq).filter(x => x != null);
        if (matched.length) {
          cursorSeq = Math.max(cursorSeq, ...matched.map(Number));
          const ts = Object.values(hits).map(r => r.ts).filter(x => x != null);
          lastAnchorAt = ts.length ? Math.max(...ts) : now();
        } else if (actions.length) {
          lastAnchorAt = now();
        }
      }

      observations.push({step: no, ok: ok, reason: reason, stage: s.stage,
                         kind: actions.length ? 'do' : 'wait'});

      if (stopped) { aborted = true; abortReason = '已停止'; break; }
      if (ok) {
        emit(no, 'done');
      } else if (outOfBudget) {
        emit(no, 'failed', {reason: reason});
        failedCount++;
        aborted = true;
        abortReason = reason + '（用例全局预算用尽）';
        break;
      } else if (s.stage === 'setup') {
        if ((plan.setup_on_fail || 'abort') === 'skip') {
          emit(no, 'skipped', {reason: reason});
          continue;
        }
        emit(no, 'failed', {reason: reason});
        failedCount++;
        aborted = true;
        abortReason = '准备步骤 ' + no + ' ' + reason + '（setup_on_fail=abort）';
        break;
      } else if (policy === 'continue') {
        emit(no, 'done', {reason: reason, continued: true});
      } else {
        emit(no, 'failed', {reason: reason});
        failedCount++;
        if (policy === 'abort') {
          aborted = true;
          abortReason = '步骤 ' + no + ' ' + reason + '（on_timeout=abort）';
          break;
        }
      }
    }

    // 无论成功、失败还是中止，都把现场恢复回去，避免污染下一条用例
    await runCleanup(plan, io, h);

    const result = {
      aborted: aborted,
      reason: abortReason,
      failedCount: failedCount,
      audit: audit,
      observations: observations,
      states: states,
    };
    h.onResult(result);
    return result;
  }

  // 执行 plan.cleanup：主流程结束后按顺序下发，恢复现场；结果不参与判定
  async function runCleanup(plan, io, hooks) {
    const h = Object.assign({}, DEFAULT_HOOKS, hooks || {});
    const frames = (plan && plan.cleanup) || [];
    for (let i = 0; i < frames.length; i++) {
      const frame = frames[i];
      const action = frameAction(frame);
      let ok = false;
      try {
        const before = await io.messageTotal();
        await io.sendFrame(frame, {no: 0, do: [{source: 'ocpp', frame: frame}],
                                   wait: [], action: action, manual: ''});
        const r = await io.waitConf({action: action, match: {}}, CLEANUP_TIMEOUT_MS,
                                    'continue', before);
        ok = !!(r && r.ok);
      } catch (e) {
        ok = false;
      }
      h.onEvent(0, 'cleanup', {index: i + 1, action: action, ok: ok});
    }
  }

  return {executePlan: executePlan, effectiveTimeout: effectiveTimeout, runCleanup: runCleanup};
});

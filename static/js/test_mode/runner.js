// 测试执行器：只解释执行服务端下发的 plan，不做判定、不碰 DOM。
//
// io = { sendFrame(frame, step), messageTotal(),
//        waitConf(matcher, timeoutMs, onTimeoutPolicy, sinceSeq) -> {ok, stopped?, ts, seq},
//        waitRequest(matcher, timeoutMs, onTimeoutPolicy, sinceSeq) -> {ok, stopped?, ts, seq},
//        sleep(ms), now(), isRunning?() }
// sinceSeq：只匹配序号大于它的新报文；C 类由 runner 传入上一条已匹配序号。
// hooks = { onStepState(no, state, detail), onResult(result), onAudit(event),
//           onTimeout(no, source, policy, elapsedMs), onStatePersist(snapshot) }
//
// 推进语义完全来自 plan.steps[i].advance_on；本文件不推断“平台主动就该发完推进”。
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

  function effectiveTimeout(t, hardCapMs) {
    if (t == null) return {ms: hardCapMs, cap: true};
    return {ms: Math.max(0, Number(t)) * 1000, cap: false};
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
    let cursorSeq = 0;      // 上一条已匹配报文序号：C 类等待从这里往后找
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

      // 间隔：只作用于平台主动报文；静态=发送前延时，动态=上一条 conf 后延时
      if (s.frame && s.interval && Number(s.interval.seconds) > 0) {
        let waitMs = Number(s.interval.seconds) * 1000;
        if (s.interval.mode === 'dynamic' && lastAnchorAt != null) {
          waitMs = Math.max(0, lastAnchorAt + waitMs - now());
        }
        emit(no, 'sending', {phase: 'interval', wait_ms: waitMs, interval: s.interval});
        await sleep(capByBudget(waitMs));
        if (!isRunning()) { aborted = true; abortReason = '已停止'; break; }
      }

      let ok = true;
      let reason = '';
      let policy = 'fail';
      let outOfBudget = false;
      let stopped = false;
      const before = await io.messageTotal();

      if (s.frame) {
        emit(no, 'sending', {phase: 'send'});
        try {
          await io.sendFrame(s.frame, s);
        } catch (e) {
          ok = false;
          reason = '发送失败：' + ((e && e.message) || e);
        }
      }

      // A/B：等待本条请求的应答（A 且 advance_on=interval 时不等）
      if (ok && s.frame && (s.kind === 'A' || s.kind === 'B')) {
        if (s.advance_on === 'conf' || s.kind === 'B') {
          const t = effectiveTimeout(
            s.conf_timeout != null ? s.conf_timeout : plan.conf_timeout, hardCapMs);
          emit(no, 'waiting', {wait: 'conf', timeout_ms: t.ms});
          const sinceSeq = Math.max(cursorSeq, before);
          const r = await io.waitConf({action: s.action || '', match: s.match || {}},
                                      capByBudget(t.ms), s.on_timeout || 'fail', sinceSeq);
          if (r && r.ok) {
            lastAnchorAt = r.ts != null ? Number(r.ts) : now();
            if (r.seq != null) cursorSeq = Math.max(cursorSeq, Number(r.seq));
          } else {
            stopped = !!(r && r.stopped);
            ok = false;
            policy = s.on_timeout || 'fail';
            reason = (r && r.mismatch) ? '应答内容不符' : '等待应答超时';
            h.onTimeout(no, 'conf', policy, t.ms);
            if (t.cap && !stopped) {
              const ev = {type: 'hard_cap', step: no, source: 'conf'};
              audit.push(ev);
              h.onAudit(ev);
            }
            outOfBudget = budgetOut();
          }
        } else {
          lastAnchorAt = now();
        }
      }

      // B/C：等待桩主动请求（action + match 均由用例声明）
      if (ok && s.await) {
        const t = effectiveTimeout(s.await.timeout, hardCapMs);
        emit(no, 'waiting', {wait: s.await.action, timeout_ms: t.ms});
        // C 类应从上一条已匹配报文之后找，早到的触发报文也算数
        const r = await io.waitRequest(
          {action: s.await.action, match: s.await.match || {}},
          capByBudget(t.ms), s.await.on_timeout || 'fail', cursorSeq);
        if (r && r.ok) {
          lastAnchorAt = r.ts != null ? Number(r.ts) : now();
          if (r.seq != null) cursorSeq = Math.max(cursorSeq, Number(r.seq));
        } else {
          stopped = !!(r && r.stopped);
          ok = false;
          policy = s.await.on_timeout || 'fail';
          reason = '等待 ' + s.await.action + ' 超时';
          h.onTimeout(no, 'request:' + s.await.action, policy, t.ms);
          if (t.cap && !stopped) {
            const ev = {type: 'hard_cap', step: no, source: 'request', action: s.await.action};
            audit.push(ev);
            h.onAudit(ev);
          }
          outOfBudget = budgetOut();
        }
      }

      // 无报文、无等待：观察/等待类按用例时长
      if (ok && !s.frame && !s.await) {
        // 先发一个 waiting 事件：服务端据此校验等待时长（也会落 step_start 审计）
        emit(no, 'waiting', {phase: 'observe'});
        const needWait = /等待|观察|等\s*\d+/.test(s.text || '');
        await sleep(capByBudget(needWait ? Math.max(1, Number(plan.wait_seconds || 3)) * 1000 : 300));
        lastAnchorAt = now();
      }

      observations.push({step: no, ok: ok, reason: reason, stage: s.stage, kind: s.kind});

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
      const m = String(frame || '').match(/^\s*\[\s*2\s*,\s*"[^"]*"\s*,\s*"([^"]+)"/);
      const action = m ? m[1] : '';
      let ok = false;
      try {
        const before = await io.messageTotal();
        await io.sendFrame(frame, {no: 0, kind: 'A', advance_on: 'conf',
                                   action: action, manual: ''});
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

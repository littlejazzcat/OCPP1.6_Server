// 测试计划渲染适配：只把服务端编译好的 plan 转成展示结构，不做执行语义判断
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.TestPlan = factory();
})(typeof window !== 'undefined' ? window : globalThis, function () {
  'use strict';

  function secondsText(t) {
    return t == null ? '不限' : (Number(t) + 's');
  }

  function adaptPlanForRender(plan) {
    const steps = (plan && plan.steps) || [];
    return steps.map(function (s) {
      const actions = s.do || [];
      const waits = s.wait || [];
      const parts = [];

      if (actions.length === 1) parts.push('发 ' + (s.action || '报文'));
      else if (actions.length > 1) parts.push('发 ' + actions.length + ' 条');
      const interval = actions.length ? (actions[0].interval || null) : null;
      if (interval && Number(interval.seconds) > 0) {
        parts.push('间隔 ' + interval.seconds + 's(' + (interval.mode === 'dynamic' ? '动态' : '静态') + ')');
      }
      waits.forEach(function (w) {
        if (w.expect === 'absent') {
          parts.push('不应出现 ' + (w.action || '报文') + '（' + secondsText(w.timeout) + '）');
        } else if (w.reply_to != null) {
          parts.push('等应答（' + secondsText(w.timeout) + '）');
        } else {
          parts.push('等 ' + (w.action || '上报')
            + (Number(w.count) > 1 ? ' ×' + w.count : '')
            + '（' + secondsText(w.timeout) + '）');
        }
      });

      const mode = actions.length && waits.length ? 'both'
        : actions.length ? 'do'
        : waits.length ? 'wait' : 'observe';
      return Object.assign({}, s, {
        stageText: s.stage === 'setup' ? '准备' : '验证',
        extraText: parts.join(' · '),
        mode: mode,
      });
    });
  }

  function planMeta(plan) {
    const steps = (plan && plan.steps) || [];
    return {
      total: steps.length,
      setup: steps.filter(function (s) { return s.stage === 'setup'; }).length,
      assert: steps.filter(function (s) { return s.stage !== 'setup'; }).length,
    };
  }

  // ==================== 报文匹配（与服务端 payload_matches 同语义） ====================
  // 协议字段是 camelCase（connectorId），服务端记录的是 snake_case，两种都认。

  function keyVariants(key) {
    const snake = String(key).replace(/[A-Z]/g, c => '_' + c.toLowerCase());
    const camel = String(key).replace(/_([a-z])/g, (_, c) => c.toUpperCase());
    return [...new Set([key, snake, camel])];
  }

  function isOperator(v, name) {
    return v !== null && typeof v === 'object' && !Array.isArray(v)
      && Object.keys(v).length === 1 && Object.prototype.hasOwnProperty.call(v, name);
  }

  function matchValue(got, want) {
    if (isOperator(want, '$in') && Array.isArray(want.$in)) {
      return want.$in.some(o => (o !== null && typeof o === 'object')
        ? JSON.stringify(got) === JSON.stringify(o)
        : String(got) === String(o));
    }
    if (isOperator(want, '$exists')) return (got !== null && got !== undefined) === !!want.$exists;
    // 数组里至少有一个元素满足该子集（2.0.1 的 getVariableResult / setVariableResult）
    if (isOperator(want, '$elem')) {
      return Array.isArray(got) && got.some(el => objectMatches(el, want.$elem));
    }
    if (want !== null && typeof want === 'object' && !Array.isArray(want)) {
      return objectMatches(got, want);
    }
    if (Array.isArray(want)) return JSON.stringify(got) === JSON.stringify(want);
    return String(got) === String(want);
  }

  // 对象按“子集”匹配：want 里的字段都要在 got 里出现且匹配，got 可以多字段
  function objectMatches(got, want) {
    if (got === null || typeof got !== 'object' || Array.isArray(got)) return false;
    return Object.entries(want).every(([k, v]) => {
      let pv;
      for (const key of keyVariants(k)) {
        if (Object.prototype.hasOwnProperty.call(got, key)) {
          pv = got[key];
          break;
        }
      }
      return matchValue(pv, v);
    });
  }

  function payloadMatches(payload, match) {
    if (!match || !Object.keys(match).length) return true;
    if (Object.keys(match).length === 1 && match.$any === true) {
      return payload !== null && typeof payload === 'object';
    }
    return objectMatches(payload, match);
  }

  return {adaptPlanForRender: adaptPlanForRender, planMeta: planMeta,
          payloadMatches: payloadMatches};

});

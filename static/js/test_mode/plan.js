// 测试计划渲染适配：只把服务端编译好的 plan 转成展示结构，不做 A/B/C 语义判断
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory();
  else root.TestPlan = factory();
})(typeof window !== 'undefined' ? window : globalThis, function () {
  'use strict';

  function adaptPlanForRender(plan) {
    const steps = (plan && plan.steps) || [];
    return steps.map(function (s) {
      const extra = [
        s.stage === 'setup' ? '准备' : '验证',
        s.interval && Number(s.interval.seconds) > 0
          ? '间隔 ' + s.interval.seconds + 's(' + (s.interval.mode === 'dynamic' ? '动态' : '静态') + ')'
          : '',
        s.await
          ? '等 ' + s.await.action + (s.await.timeout == null ? '（不限）' : '（' + s.await.timeout + 's）')
          : '',
        s.frame && s.conf_timeout != null ? '应答 ' + s.conf_timeout + 's' : '',
      ].filter(Boolean).join(' · ');
      return Object.assign({}, s, {
        stageText: s.stage === 'setup' ? '准备' : '验证',
        extraText: extra,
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

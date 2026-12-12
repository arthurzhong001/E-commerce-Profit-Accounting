'use strict';

(function exposeWorkbenchClient(global) {
  const storageKey = 'skuWorkbenchPairing';
  const defaultPort = 8765;
  const missingReceipt = '未收到工作台保存确认。可到工作台查看，或按原商品和原 SKU 信息重新推送。';

  function normalizePairing(value) {
    const rawPort = String(value?.port ?? defaultPort).trim();
    const port = Number(rawPort);
    if (!/^\d{1,5}$/.test(rawPort) || port < 1 || port > 65535) {
      throw new Error('请输入 1 至 65535 之间的本机端口。');
    }
    const token = typeof value?.token === 'string' ? value.token.trim() : '';
    if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
      throw new Error('请复制工作台生成的 43 位配对码。');
    }
    return {port, token};
  }

  function createWorkbenchClient(pairing, fetcher = global.fetch) {
    const {port, token} = normalizePairing(pairing);
    const endpoint = `http://127.0.0.1:${port}`;

    async function request(path, body) {
      const options = {
        method: body === undefined ? 'GET' : 'POST',
        headers: {Authorization: `Bearer ${token}`, Accept: 'application/json'},
        credentials: 'omit', redirect: 'error', cache: 'no-store', referrerPolicy: 'no-referrer',
        signal: global.AbortSignal?.timeout?.(10000),
      };
      if (body !== undefined) {
        options.headers['Content-Type'] = 'application/json';
        options.body = JSON.stringify(body);
      }
      let response;
      try {
        response = await fetcher(endpoint + path, options);
      } catch {
        throw new Error(body === undefined
          ? '无法连接本机 SKU 工作台。请确认工作台正在运行，端口与配对设置一致。'
          : missingReceipt);
      }
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        let message = typeof data?.error === 'string'
          ? data.error.split(token).join('****').slice(0, 300)
          : `SKU 工作台请求失败（HTTP ${response.status}）。`;
        if (response.status === 401) message = '本机配对码失效。请从工作台复制当前配对码重新配对。';
        const error = new Error(message);
        error.status = response.status;
        throw error;
      }
      if (!data || typeof data !== 'object') {
        throw new Error(body === undefined ? '本机服务未返回 SKU 工作台数据。' : missingReceipt);
      }
      return data;
    }

    return {
      async listSkus(query = '') {
        const params = new URLSearchParams({q: String(query).trim()});
        const data = await request(`/api/ingest/browser/skus?${params}`);
        if (!Array.isArray(data.items)) throw new Error('本机服务未返回 SKU 列表。');
        return data.items;
      },
      async ingest(payload) {
        const data = await request('/api/ingest/browser', payload);
        if (!Number.isSafeInteger(data.sku_id) || data.sku_id < 1) {
          throw new Error(missingReceipt);
        }
        return data;
      },
      async ingestDiscovery(payload) {
        const data = await request('/api/discovery/ingest', payload);
        if (!data.ok) throw new Error('工作台未确认发现池入库。');
        return data;
      },
      skuUrl(id) {
        if (!Number.isSafeInteger(id) || id < 1) throw new Error('无效的 SKU 编号。');
        return `${endpoint}/?sku=${id}`;
      },
    };
  }

  const api = {createWorkbenchClient, normalizePairing, storageKey, defaultPort};
  if (typeof module === 'object' && module.exports) module.exports = api;
  else global.WorkbenchClient = api;
})(globalThis);

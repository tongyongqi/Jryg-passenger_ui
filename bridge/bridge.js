/**
 * Node.js 桥接脚本 — Python ↔ miniprogram-automator
 *
 * 通信协议：Python 通过 stdin 发送 JSON 指令，Node 通过 stdout 返回 JSON 结果。
 * 每条消息以换行符分隔（JSONL 协议）。
 *
 * 指令格式（stdin →）:
 *   {"cmd": "connect", "wsEndpoint": "ws://127.0.0.1:9421"}
 *   {"cmd": "tap", "selector": ".login-btn"}
 *   {"cmd": "input", "selector": ".phone-input", "text": "13800138000"}
 *   {"cmd": "scroll", "direction": "down", "distance": 100}
 *   {"cmd": "navigate", "url": "pages/login/login"}
 *   {"cmd": "back"}
 *   {"cmd": "screenshot", "filename": "test.png"}
 *   {"cmd": "currentPage"}
 *   {"cmd": "pageData"}
 *   {"cmd": "elementExists", "selector": ".btn"}
 *   {"cmd": "disconnect"}
 *
 * 响应格式（← stdout）:
 *   {"status": "ok", "data": {...}}
 *   {"status": "error", "error": "错误信息"}
 */

const automator = require('miniprogram-automator');
const fs = require('fs');
const path = require('path');
const readline = require('readline');
const { performance } = require('perf_hooks');

let miniProgram = null;
let screenshotDir = 'screenshots';

const rl = readline.createInterface({
  input: process.stdin,
  output: process.stdout,
  terminal: false,
});

// 确保截图目录存在
function ensureDir(dir) {
  if (!fs.existsSync(dir)) {
    fs.mkdirSync(dir, { recursive: true });
  }
}

// 解析选择器：支持 .class、#id、纯文本
function parseSelector(selector) {
  if (!selector) return null;
  // miniprogram-automator 的 $() 接受选择器字符串
  return selector;
}

// 带超时的 Promise 包装 — 防止 automator RPC 调用永久阻塞
function withTimeout(promise, ms, label) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      timer = setTimeout(() => {
        const error = new Error(`${label}超时 (${ms}ms)`);
        error.name = 'TimeoutError';
        reject(error);
      }, ms);
    }),
  ]).finally(() => clearTimeout(timer));
}

function nativeElementState(selector) {
  const pages = getCurrentPages();
  const page = pages[pages.length - 1];
  if (!page) return { path: '', stable: false, count: 0, visible: false };

  return new Promise((resolve, reject) => {
    wx.createSelectorQuery().selectAll(selector).fields({
      size: true,
      rect: true,
      computedStyle: ['display', 'visibility', 'opacity'],
    }, nodes => {
      try {
        if (!Array.isArray(nodes)) throw new Error(`选择器查询未返回数组: ${selector}`);
        const current = getCurrentPages();
        resolve({
          path: page.route,
          stable: current[current.length - 1] === page,
          count: nodes.length,
          visible: nodes.some(node => node.width > 0 && node.height > 0 &&
            node.display !== 'none' && node.visibility !== 'hidden' &&
            node.visibility !== 'collapse' && Number(node.opacity ?? 1) > 0),
        });
      } catch (err) {
        reject(err);
      }
    }).exec();
  });
}

async function queryElements(program, selector, waitMs = 0, visible = false) {
  if (typeof selector !== 'string' || !selector.trim()) throw new Error('元素查询缺少 selector');
  if (!Number.isSafeInteger(waitMs) || waitMs < 0 || waitMs > 60000) {
    throw new Error('元素等待时间必须为 0 到 60000 毫秒');
  }
  const deadline = performance.now() + (waitMs || 2500);
  let last = { path: '', stable: false, count: 0, visible: false };
  do {
    const remaining = Math.max(1, Math.ceil(deadline - performance.now()));
    last = await withTimeout(program.evaluate(nativeElementState, selector), Math.min(2500, remaining),
      `原生元素查询 ${selector}（最近路由: ${last.path || '未知'}）`);
    if (last.stable && (!waitMs || (visible ? last.visible : last.count > 0))) {
      return { ...last, exists: last.count > 0 };
    }
    const delay = Math.min(200, Math.max(0, deadline - performance.now()));
    if (delay) await new Promise(resolve => setTimeout(resolve, delay));
  } while (performance.now() < deadline);
  if (!last.stable) throw new Error(`查询期间页面持续变化: ${selector}，最近路由: ${last.path || '未知'}`);
  return { ...last, exists: last.count > 0 };
}

function dispatchPrivacyTap(expectedPath, selector, expiresAt) {
  const pages = getCurrentPages();
  const page = pages[pages.length - 1];
  if (page?.route !== expectedPath) return false;

  return new Promise((resolve, reject) => {
    wx.createSelectorQuery().selectAll(selector).boundingClientRect(nodes => {
      try {
        const current = getCurrentPages();
        if (Date.now() >= expiresAt || current[current.length - 1] !== page || !nodes?.length) {
          return resolve(false);
        }
        if (nodes.length !== 1) throw new Error(`选择器 ${selector} 匹配到多个元素`);
        const node = nodes[0];
        if (!(node.width > 0 && node.height > 0)) return resolve(false);

        const dataset = node.dataset;
        const binding = dataset?.eventOpts;
        if (JSON.stringify(binding) !== JSON.stringify([['tap', [['agree']]]]) || typeof page.__e !== 'function') {
          throw new Error(`同意按钮 ${selector} 的 tap 绑定已变化，未派发事件`);
        }
        const target = { id: node.id, dataset };
        page.__e({ type: 'tap', target, currentTarget: target, detail: {}, timeStamp: Date.now() });
        resolve(true);
      } catch (err) {
        reject(err);
      }
    }).exec();
  });
}

async function ensurePrivacyConsent(program, timeoutMs) {
  const privacyPath = 'pages/personalCenter/mySetting/privacyCenter/serviceNotice/index';
  const homePath = 'pages/index/index';
  const agreeSelector = '.btn .agree';
  const elementQueryTimeoutMs = 2500;
  const deadline = performance.now() + timeoutMs;
  let lastPath = '';
  let method = null;
  let useTapEvent = false;
  let waitingFor = `隐私页 ${privacyPath} 或已同意的首页`;

  function remaining() {
    return Math.max(0, Math.ceil(deadline - performance.now()));
  }

  async function withinBudget(label, operation, maxMs = timeoutMs) {
    const ms = Math.min(remaining(), maxMs);
    if (!ms) throw new Error(`等待${waitingFor}超时`);
    return withTimeout(operation(), ms, label);
  }

  try {
    while (remaining()) {
      const page = await withinBudget(`等待${waitingFor}（获取当前页面）`, () => program.currentPage());
      lastPath = (page?.path || '').replace(/^\//, '');

      if (!method && lastPath === privacyPath) {
        waitingFor = `隐私页按钮 ${agreeSelector}`;
        if (!useTapEvent) {
          let buttons = [];
          try {
            buttons = await withinBudget(`查找 ${agreeSelector}`, () => page.$$(agreeSelector), elementQueryTimeoutMs);
          } catch (err) {
            if (err.name !== 'TimeoutError') throw err;
            useTapEvent = true;
          }
          if (buttons.length > 1) throw new Error(`选择器 ${agreeSelector} 匹配到多个元素`);
          if (buttons.length === 1) {
            await withinBudget(`点击 ${agreeSelector}`, () => buttons[0].tap(), elementQueryTimeoutMs);
            method = 'sdk_tap';
          }
        }
        if (useTapEvent) {
          waitingFor = `派发隐私页按钮 ${agreeSelector} 的 tap 事件`;
          const expiry = Date.now() + Math.min(remaining(), elementQueryTimeoutMs);
          const dispatched = await withinBudget(waitingFor, () =>
            program.evaluate(dispatchPrivacyTap, privacyPath, agreeSelector, expiry), elementQueryTimeoutMs);
          if (dispatched) method = 'tap_event';
        }
        if (method) waitingFor = `确认同意后返回首页 ${homePath}`;
      } else if (lastPath === homePath) {
        if (!method) {
          waitingFor = `隐私页 ${privacyPath} 或已同意的首页`;
        }
        const agreed = await withinBudget('读取隐私同意记录', () =>
          program.callWxMethod('getStorageSync', 'agreePrivacyPolicy')) === '1';
        if (agreed) {
          waitingFor = `首页 ${homePath} 渲染完成`;
          const ready = await withinBudget(`确认${waitingFor}`, () => program.evaluate(function (expectedPath) {
            const pages = getCurrentPages();
            const current = pages[pages.length - 1];
            if (current?.route !== expectedPath) return false;
            return new Promise(resolve => {
              wx.createSelectorQuery().select('.index').boundingClientRect(rect => {
                resolve(Boolean(rect && rect.width > 0 && rect.height > 0));
              }).exec();
            });
          }, homePath), elementQueryTimeoutMs);
          if (ready) return { clicked: method === 'sdk_tap', method: method || 'already_agreed', path: homePath };
        }
      }

      const delay = Math.min(200, remaining());
      if (delay) await new Promise(resolve => setTimeout(resolve, delay));
    }
    throw new Error(`等待${waitingFor}超时`);
  } catch (err) {
    throw new Error(`${err.message}（总预算 ${timeoutMs}ms，最近路由：${lastPath || '未知'}）`);
  }
}

// 发送 JSON 响应
function sendResponse(status, dataOrError) {
  const msg = { status };
  if (status === 'ok') {
    msg.data = dataOrError || {};
  } else {
    msg.error = dataOrError || 'unknown error';
  }
  process.stdout.write(JSON.stringify(msg) + '\n');
}

// 处理每条指令
async function handleCommand(cmdObj) {
  const { cmd } = cmdObj;

  try {
    switch (cmd) {
      // ===== 连接管理 =====
      case 'connect': {
        const { wsEndpoint } = cmdObj;
        miniProgram = await automator.connect({ wsEndpoint });
        sendResponse('ok', { connected: true });
        break;
      }

      case 'disconnect': {
        if (miniProgram) {
          const program = miniProgram;
          miniProgram = null;
          await program.disconnect();
        }
        sendResponse('ok', { disconnected: true });
        break;
      }

      // ===== 页面操作 =====
      case 'ensurePrivacyConsent': {
        const { timeoutMs } = cmdObj;
        if (!Number.isSafeInteger(timeoutMs) || timeoutMs <= 0 || timeoutMs > 60000) {
          throw new Error('隐私确认超时必须为 1 到 60000 毫秒');
        }
        if (!miniProgram) throw new Error('微信开发者工具未连接');
        sendResponse('ok', await ensurePrivacyConsent(miniProgram, timeoutMs));
        break;
      }

      case 'currentPage': {
        const page = await miniProgram.currentPage();
        sendResponse('ok', { path: page.path });
        break;
      }

      case 'pageData': {
        const page = await miniProgram.currentPage();
        const data = await page.data();
        sendResponse('ok', { data });
        break;
      }

      case 'relaunch':
      case 'navigate': {
        const { url } = cmdObj;
        const method = cmd === 'relaunch' ? 'reLaunch' : 'navigateTo';
        await withTimeout(miniProgram.evaluate(function (target, navigationMethod) {
          const expectedPath = target.split('?')[0].replace(/^\//, '');
          const originalPages = getCurrentPages();
          const originalPage = originalPages[originalPages.length - 1];
          const deadline = Date.now() + 6000;
          return new Promise((resolve, reject) => {
            let timer;
            function finish(error) {
              clearInterval(timer);
              if (error) reject(error);
              else resolve(true);
            }
            function checkRoute() {
              const pages = getCurrentPages();
              const current = pages[pages.length - 1];
              if (current && current !== originalPage && current.route === expectedPath) {
                finish();
              } else if (Date.now() >= deadline) {
                finish(new Error(`导航未到达 ${expectedPath}，当前页面: ${current?.route || '未知'}`));
              }
            }
            timer = setInterval(checkRoute, 100);
            try {
              wx[navigationMethod]({
                url: target,
                success: checkRoute,
                fail: error => finish(new Error(error.errMsg)),
              });
              checkRoute();
            } catch (error) {
              finish(error);
            }
          });
        }, url, method), 6500, `导航到 ${url}`);
        sendResponse('ok', { navigated: url });
        break;
      }

      case 'back': {
        await miniProgram.navigateBack();
        sendResponse('ok', { back: true });
        break;
      }

      // ===== 元素操作 =====
      case 'tap': {
        const { selector } = cmdObj;
        const page = await miniProgram.currentPage();
        const el = await page.$(parseSelector(selector));
        if (!el) throw new Error(`元素未找到: ${selector}`);
        await el.tap();
        sendResponse('ok', { tapped: selector });
        break;
      }

      case 'tapByText': {
        const { text } = cmdObj;
        const page = await withTimeout(miniProgram.currentPage(), 5000, '获取当前页面');
        const RPC_TIMEOUT = 3000;
        const selectors = ['button', '.weui-btn', '.btn', '.agree-btn', '.confirm-btn'];
        let tapped = false;

        for (const sel of selectors) {
          if (tapped) break;
          try {
            const els = await withTimeout(page.$$(sel), RPC_TIMEOUT, `查找 ${sel}`);
            for (const el of els) {
              if (tapped) break;
              try {
                const innerText = await withTimeout(el.text(), RPC_TIMEOUT, '获取文本');
                if (innerText && innerText.indexOf(text) >= 0) {
                  await withTimeout(el.tap(), RPC_TIMEOUT, '点击元素');
                  sendResponse('ok', { tapped: true, selector: sel, text: innerText });
                  tapped = true;
                }
              } catch (e) { /* continue */ }
            }
          } catch (e) { /* continue */ }
        }

        if (!tapped) {
          throw new Error(`未找到包含文本 "${text}" 的可点击元素`);
        }
        break;
      }

      case 'elementByText': {
        // 检查是否存在包含指定文本的元素
        const { text } = cmdObj;
        const page = await withTimeout(miniProgram.currentPage(), 5000, '获取当前页面');

        let found = false;
        const RPC_TIMEOUT = 3000;
        const selectors = ['button', '.weui-btn', '.btn', '.agree-btn', '.confirm-btn', '.text'];

        for (const sel of selectors) {
          if (found) break;
          try {
            const els = await withTimeout(page.$$(sel), RPC_TIMEOUT, `查找 ${sel}`);
            for (const el of els) {
              if (found) break;
              try {
                const innerText = await withTimeout(el.text(), RPC_TIMEOUT, '获取文本');
                if (innerText && innerText.indexOf(text) >= 0) {
                  found = true;
                }
              } catch (e) { /* continue */ }
            }
          } catch (e) { /* continue */ }
        }

        sendResponse('ok', { exists: found, text });
        break;
      }

      case 'input': {
        const { selector, text } = cmdObj;
        const page = await miniProgram.currentPage();
        const el = await page.$(parseSelector(selector));
        if (!el) throw new Error(`元素未找到: ${selector}`);
        await el.input(text);
        sendResponse('ok', { input: { selector, text } });
        break;
      }

      case 'longPress': {
        const { selector, duration } = cmdObj;
        const page = await miniProgram.currentPage();
        const el = await page.$(parseSelector(selector));
        if (!el) throw new Error(`元素未找到: ${selector}`);
        await el.longPress(duration || 1000);
        sendResponse('ok', { longPressed: selector });
        break;
      }

      case 'elementExists':
      case 'elementVisible':
      case 'elementCount': {
        const { selector, waitMs = 0 } = cmdObj;
        const state = await queryElements(miniProgram, selector, waitMs, cmd === 'elementVisible');
        sendResponse('ok', state);
        break;
      }

      // ===== 滚动 =====
      case 'scroll': {
        const { direction, distance } = cmdObj;
        const page = await miniProgram.currentPage();
        if (direction === 'down') {
          await page.waitFor(200);
          // 使用 evaluate 执行滚动
          await miniProgram.evaluate(`wx.pageScrollTo({scrollTop: ${distance || 100}, duration: 300})`);
        } else if (direction === 'up') {
          await miniProgram.evaluate(`wx.pageScrollTo({scrollTop: -${distance || 100}, duration: 300})`);
        }
        sendResponse('ok', { scrolled: { direction, distance } });
        break;
      }

      // ===== 截图 =====
      case 'screenshot': {
        const { filename, dir, timeoutMs = 5000 } = cmdObj;
        if (!Number.isSafeInteger(timeoutMs) || timeoutMs <= 0 || timeoutMs > 60000) {
          throw new Error('截图等待时间必须为 1 到 60000 毫秒');
        }
        const saveDir = dir || screenshotDir;
        ensureDir(saveDir);
        const filepath = path.join(saveDir, filename);
        const data = await withTimeout(miniProgram.screenshot(), timeoutMs, '截图');
        await fs.promises.writeFile(filepath, data, 'base64');
        sendResponse('ok', { path: filepath });
        break;
      }

      // ===== evaluate =====
      case 'evaluate': {
        const { expression } = cmdObj;
        const result = await miniProgram.evaluate(expression);
        sendResponse('ok', { result });
        break;
      }

      // ===== waitFor =====
      case 'waitFor': {
        const { ms } = cmdObj;
        await miniProgram.waitFor(ms || 1000);
        sendResponse('ok', { waited: ms });
        break;
      }

      default:
        sendResponse('error', `未知指令: ${cmd}`);
    }
  } catch (err) {
    sendResponse('error', err.message || String(err));
  }
}

// 监听 stdin
rl.on('line', (line) => {
  if (!line.trim()) return;
  try {
    const cmdObj = JSON.parse(line);
    handleCommand(cmdObj);
  } catch (e) {
    sendResponse('error', `JSON 解析失败: ${e.message}`);
  }
});

rl.on('close', () => process.exit(0));

// 输出就绪信号
sendResponse('ok', { ready: true });

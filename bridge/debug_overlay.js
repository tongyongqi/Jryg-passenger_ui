/**
 * 调试脚本 — 探测隐私政策弹窗元素
 */
const automator = require('miniprogram-automator');

const sleep = (ms) => new Promise(r => setTimeout(r, ms));

(async () => {
  try {
    const mp = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9421' });
    console.log('[OK] connected');

    const page = await mp.currentPage();
    console.log('[OK] currentPage:', page.path);

    // 获取页面数据
    try {
      const data = await page.data();
      console.log('[OK] page.data keys:', Object.keys(data).join(', '));
      // 打印一些关键字段
      for (const key of Object.keys(data)) {
        if (key.toLowerCase().includes('privacy') || key.toLowerCase().includes('agree') || key.toLowerCase().includes('protocol')) {
          console.log(`  ${key}:`, JSON.stringify(data[key]).substring(0, 200));
        }
      }
    } catch (e) { console.log('[FAIL] page.data:', e.message); }

    // 获取页面 WXML
    try {
      const wxml = await page.wxml();
      console.log('[OK] page.wxml length:', wxml.length);
      console.log('[OK] page.wxml contains 同意:', wxml.indexOf('同意') >= 0);
      console.log('[OK] page.wxml contains 不同意:', wxml.indexOf('不同意') >= 0);
      console.log('[OK] page.wxml contains button:', wxml.indexOf('button') >= 0);
    } catch (e) { console.log('[FAIL] page.wxml:', e.message); }

    // 查找所有 button
    try {
      const btns = await page.$$('button');
      console.log('[OK] buttons count:', btns.length);
      for (let i = 0; i < btns.length; i++) {
        try {
          const t = await btns[i].text();
          console.log(`  button[${i}] text:`, t);
        } catch (e) { console.log(`  button[${i}] text error:`, e.message); }
      }
    } catch (e) { console.log('[FAIL] buttons:', e.message); }

    // 查找 view
    try {
      const views = await page.$$('view');
      console.log('[OK] views count:', views.length);
    } catch (e) { console.log('[FAIL] views:', e.message); }

    // 截图
    try {
      await page.screenshot({ path: '../screenshots/debug_overlay.png' });
      console.log('[OK] screenshot saved');
    } catch (e) { console.log('[FAIL] screenshot:', e.message); }

    // 尝试 page.callMethod 调用同意
    try {
      console.log('[INFO] trying callMethod...');
      const result = await page.callMethod('__f__', '同意');  // 尝试触发
      console.log('[OK] callMethod result:', result);
    } catch (e) { console.log('[FAIL] callMethod:', e.message); }

    await mp.disconnect();
    process.exit(0);
  } catch (e) {
    console.error('[ERROR]', e.message);
    process.exit(1);
  }
})();

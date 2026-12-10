/**
 * 调试脚本 — 探测 miniprogram-automator 可用的 API
 */
const automator = require('miniprogram-automator');

(async () => {
  try {
    const mp = await automator.connect({ wsEndpoint: 'ws://127.0.0.1:9421' });
    console.log('[OK] connected');

    const page = await mp.currentPage();
    console.log('[OK] currentPage:', page.path);

    // 测试 page.data()
    try {
      const data = await page.data();
      console.log('[OK] page.data():', JSON.stringify(data).substring(0, 500));
    } catch (e) { console.log('[FAIL] page.data():', e.message); }

    // 测试 $$('button')
    try {
      const btns = await page.$$('button');
      console.log('[OK] $$("button") count:', btns.length);
      if (btns.length > 0) {
        const btn = btns[0];
        console.log('  button methods:', Object.getOwnPropertyNames(Object.getPrototypeOf(btn)));

        // 测试 tap
        // await btn.tap();
        // console.log('  [OK] btn.tap()');

        // 测试 attribute
        try {
          const attrs = await btn.attribute();
          console.log('  [OK] btn.attribute():', JSON.stringify(attrs).substring(0, 200));
        } catch (e) { console.log('  [FAIL] btn.attribute():', e.message); }

        // 测试 text (property)
        try {
          // miniprogram-automator element 没有 .text，但有 .wxml()
        } catch (e) {}

        // 测试 wxml
        try {
          const wxml = await Promise.race([
            btn.wxml(),
            new Promise((_, reject) => setTimeout(() => reject(new Error('wxml timeout 3s')), 3000))
          ]);
          console.log('  [OK] btn.wxml():', wxml.substring(0, 200));
        } catch (e) { console.log('  [FAIL] btn.wxml():', e.message); }

        // 测试 outerWxml
        try {
          const owxml = await Promise.race([
            btn.outerWxml(),
            new Promise((_, reject) => setTimeout(() => reject(new Error('outerWxml timeout 3s')), 3000))
          ]);
          console.log('  [OK] btn.outerWxml():', owxml.substring(0, 200));
        } catch (e) { console.log('  [FAIL] btn.outerWxml():', e.message); }
      }
    } catch (e) { console.log('[FAIL] $$("button"):', e.message); }

    // 测试 page.$('.btn')
    try {
      const el = await page.$('.btn');
      if (el) {
        console.log('[OK] $(".btn") found');
      } else {
        console.log('[OK] $(".btn") not found (null)');
      }
    } catch (e) { console.log('[FAIL] $(".btn"):', e.message); }

    // 测试 page.callMethod
    try {
      // 列出页面方法
      console.log('[INFO] page methods:', Object.getOwnPropertyNames(Object.getPrototypeOf(page)));
    } catch (e) { console.log('[FAIL] page methods:', e.message); }

    // 截图
    try {
      await page.screenshot({ path: '../screenshots/debug_page.png' });
      console.log('[OK] screenshot saved');
    } catch (e) { console.log('[FAIL] screenshot:', e.message); }

    await mp.disconnect();
    process.exit(0);
  } catch (e) {
    console.error('[ERROR]', e.message);
    process.exit(1);
  }
})();

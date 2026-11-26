import {test,expect} from '@playwright/test';
for(const [name,width,height] of [['desktop',1440,1000],['mobile',390,844]]) {
  test('stop loss delay option persists and fits '+name,async({page})=>{
    await page.setViewportSize({width,height});
    await page.goto('./');
    await page.locator('[name=username]').fill('frontend-e2e');
    await page.locator('[name=password]').fill('frontend-test-only');
    await page.locator('#login-form button[type=submit]').click();
    await expect(page.locator('.app')).toBeVisible();
    await page.locator('[data-action=create]').click();
    await page.locator('[data-draft=name]').fill('SL delay '+name);
    await expect(page.locator('[data-draft-toggle=slDelayOn]')).toHaveCount(0);
    await page.locator('[data-draft-toggle=slOn]').click();
    const toggle=page.locator('[data-draft-toggle=slDelayOn]');
    await expect(toggle).toHaveAttribute('aria-checked','false');
    await toggle.click();
    await expect(toggle).toHaveAttribute('aria-checked','true');
    await page.locator('[data-draft=slDelaySeconds]').fill('47');
    await expect(page.locator('#rule-summary')).toContainText('השהיה 47 שניות');
    await toggle.scrollIntoViewIfNeeded();
    expect(await page.locator('.stop-loss-delay').evaluate(el=>el.scrollWidth<=el.clientWidth)).toBe(true);
    await page.screenshot({path:'test-results/stop-loss-delay-'+name+'.png',fullPage:true});
    await page.locator('#rule-form button[type=submit]').click();
    await expect(page.locator('[data-testid=rules-table]')).toBeVisible();
    const result=await page.request.get('/demo/api/v1/rules');
    const rule=(await result.json()).items.find(r=>r.spec.name==='SL delay '+name);
    expect(rule.spec.stop_loss_delay_enabled).toBe(true);
    expect(rule.spec.stop_loss_delay_seconds).toBe(47);
    await page.locator('[data-edit="'+rule.id+'"]').first().click();
    await expect(toggle).toHaveAttribute('aria-checked','true');
    await expect(page.locator('[data-draft=slDelaySeconds]')).toHaveValue('47');
    await toggle.click();
    await page.locator('#rule-form button[type=submit]').click();
    await expect(page.locator('[data-testid=rules-table]')).toBeVisible();
    const saved=await page.request.get('/demo/api/v1/rules/'+rule.id);
    expect((await saved.json()).spec.stop_loss_delay_enabled).toBe(false);
  });
}

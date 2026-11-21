import {expect} from '@playwright/test';
const recipients=['danielhershkovitz8@gmail.com','str.shmuel@gmail.com','dvir@dvirtechnologies.com'];

export async function checkTradeExport(page){
 const errors=[];page.on('pageerror',e=>errors.push(e.message));
 let submissions=[],jobs=[];
 await page.route('**/demo/api/v1/trade-exports',async route=>{
  const request=route.request();
  if(request.method()==='POST'){
   const body=request.postDataJSON();submissions.push(body);
   jobs=[{id:'fake-export-job',recipient:body.recipient,filters:body.filters,status:'SENT',row_count:6}];
   await route.fulfill({status:202,json:jobs[0]});
  }else await route.fulfill({json:{recipients,transport_enabled:true,jobs}});
 });
 await page.locator('#f-asset').selectOption('ETH');
 await page.locator('#f-tf').selectOption('1h');
 await page.locator('#f-side').selectOption('UP');
 await expect(page.locator('[data-kpi="Total trades"]')).toHaveText('6');
 await page.locator('[data-action=export-trades]').click();
 const dialog=page.getByRole('dialog');await expect(dialog).toContainText('ייצוא עסקאות ל־Excel במייל');
 await expect(dialog.locator('[name=export-recipient]')).toHaveCount(3);
 await expect(dialog.locator('button[type=submit]')).toBeDisabled();
 expect(submissions).toHaveLength(0);
 await dialog.locator('[value="dvir@dvirtechnologies.com"]').check();
 await expect(dialog.locator('button[type=submit]')).toBeEnabled();
 await dialog.locator('.export-scope summary').click();await expect(dialog.locator('.export-filters')).toContainText('ETH');
 await page.screenshot({path:'test-results/trade-export-desktop.png',fullPage:true});
 await page.setViewportSize({width:390,height:844});
 expect(await dialog.evaluate(el=>el.scrollWidth<=el.clientWidth)).toBeTruthy();
 const sendBox=await dialog.locator('button[type=submit]').boundingBox();
 expect(sendBox.y+sendBox.height).toBeLessThanOrEqual(844);
 const hostBox=await dialog.locator('demo-trade-export').boundingBox();
 expect(sendBox.y+sendBox.height).toBeLessThanOrEqual(hostBox.y+hostBox.height);
 await page.screenshot({path:'test-results/trade-export-mobile.png',fullPage:true});
 await dialog.locator('button[type=submit]').click();
 await expect(dialog.locator('[data-export-job-status]')).toContainText('התקבל אצל שרת הדואר');
 expect(submissions).toHaveLength(1);
 expect(submissions[0].recipient).toBe('dvir@dvirtechnologies.com');
 expect(submissions[0].filters).toMatchObject({asset:'ETH',timeframe:'1h',side:'UP'});
 expect(submissions[0].filters).not.toHaveProperty('limit');expect(submissions[0].filters).not.toHaveProperty('offset');
 await dialog.locator('[data-export-refresh]').click();expect(submissions).toHaveLength(1);
 await dialog.getByRole('button',{name:'סגירה',exact:true}).click();await expect(dialog).toHaveCount(0);
 expect(errors).toEqual([]);
 await page.unroute('**/demo/api/v1/trade-exports');
 await page.setViewportSize({width:1440,height:1000});
 await page.locator('[data-action=clear]').click();
 await expect(page.locator('[data-kpi="Total trades"]')).toHaveText('12');
}

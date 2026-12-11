const { chromium } = require('playwright');

function formatDate(date) {
  const mm = String(date.getMonth() + 1).padStart(2, '0');
  const dd = String(date.getDate()).padStart(2, '0');
  const yyyy = date.getFullYear();
  return `${mm}/${dd}/${yyyy}`;
}

(async () => {
  const browser = await chromium.launch({
    headless: true,
    args: ['--disable-blink-features=AutomationControlled']
  });

  const context = await browser.newContext({
    acceptDownloads: true,
    userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
    viewport: { width: 1280, height: 800 },
    locale: 'en-US',
    timezoneId: 'America/Chicago'
  });

  await context.addInitScript(() => {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  });

  const page = await context.newPage();

  try {
    // 1. Go to the public homepage and click the Client Login link to initiate Auth0 cleanly
    await page.goto('https://www.thedatabank.com/', {
      waitUntil: 'networkidle'
    });
    console.log('Homepage URL:', page.url());

    // Click the Client Login / Login link in the top navigation
    const loginLink = page.locator('a:has-text("Client Login"), a:has-text("Login"), a[href*="auth0.com"]').first();
    await loginLink.click();

    // 2. Wait for the Auth0 login fields to appear, fill them in, and submit
    await page.waitForURL('**/*auth0.com/**', { timeout: 20000 });
    console.log('Reached Auth0 URL:', page.url());

    const emailInput = page.locator('input[name="email"], input[name="username"], input[type="email"], input[type="text"]').first();
    await emailInput.waitFor({ state: 'visible', timeout: 15000 });
    await emailInput.fill(process.env.DATABANK_USER);

    const passwordInput = page.locator('input[name="password"], input[type="password"]').first();
    await passwordInput.fill(process.env.DATABANK_PASS);

    await page.locator('button[type="submit"], button[name="submit"], input[type="submit"]').first().click();

    // Wait for Auth0 to redirect back to www3.thedatabank.com
    await page.waitForURL('**/www3.thedatabank.com/**', { timeout: 30000 });
    await page.waitForLoadState('networkidle');
    console.log('Logged in successfully. URL:', page.url());

    // 3. Go to the PowerMail Email Report page
    await page.goto('https://www3.thedatabank.com/dbanksql/ems-admin/powermail/Emailrpt.asp', {
      waitUntil: 'networkidle'
    });

    // 4. Set the dropdown menus by their visible labels
    await page.getByLabel(/Publication/i).selectOption({ label: 'Weekly Newsletter' });
    await page.getByLabel(/Campaign/i).selectOption({ label: 'Any campaign' });

    // 5. Calculate End Date (today) and Start Date (7 days ago)
    const today = new Date();
    const sevenDaysAgo = new Date();
    sevenDaysAgo.setDate(today.getDate() - 7);

    const startDateStr = formatDate(sevenDaysAgo);
    const endDateStr = formatDate(today);
    console.log(`Setting date range: ${startDateStr} to ${endDateStr}`);

    const dateInputs = page.locator('input[type="text"][name*="date" i], input[type="text"][id*="date" i]');
    await dateInputs.nth(0).fill(startDateStr);
    await dateInputs.nth(1).fill(endDateStr);

    await page.screenshot({ path: 'debug_screen.png', fullPage: true });

    // 6. Trigger the CSV download
    const [download] = await Promise.all([
      page.waitForEvent('download', { timeout: 60000 }),
      page.locator('input[value*="CSV" i], button:has-text("CSV"), a:has-text("CSV"), input[value*="Export" i], button:has-text("Export")').first().click()
    ]);

    // 7. Save the CSV for the email step
    await download.saveAs('./newsletter_report.csv');
    console.log('Report downloaded successfully.');
  } catch (error) {
    console.error('Automation failed at URL:', page.url());
    console.error(error);
    await page.screenshot({ path: 'debug_screen.png', fullPage: true });
    process.exit(1);
  } finally {
    await browser.close();
  }
})();

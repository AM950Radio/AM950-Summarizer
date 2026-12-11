const { chromium } = require('playwright');

(async () => {
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ acceptDownloads: true });
  const page = await context.newPage();

  try {
    // 1. Go to the login page
    await page.goto('https://www.thedatabank.com/login', { waitUntil: 'networkidle' }); // <-- UPDATE THIS URL

    // 2. Fill in credentials and log in
    await page.fill('input[name="username"]', process.env.DATABANK_USER); // <-- UPDATE THIS SELECTOR
    await page.fill('input[name="password"]', process.env.DATABANK_PASS); // <-- UPDATE THIS SELECTOR
    await page.click('button[type="submit"]'); // <-- UPDATE THIS SELECTOR
    await page.waitForLoadState('networkidle');

    // 3. Navigate directly to your PowerMail opens/clicks report page
    await page.goto('https://YOUR_ORG.thedatabank.com/path-to-report-page', { waitUntil: 'networkidle' }); // <-- UPDATE THIS URL

    // 4. Click the CSV export button and capture the download
    const [download] = await Promise.all([
      page.waitForEvent('download', { timeout: 60000 }),
      page.click('text="Export CSV"') // <-- UPDATE THIS SELECTOR
    ]);

    // 5. Save the downloaded CSV to the runner's root directory
    await download.saveAs('./newsletter_report.csv');
    console.log('Report downloaded successfully.');
  } catch (error) {
    console.error('Automation failed:', error);
    process.exit(1);
  } finally {
    await browser.close();
  }
})();

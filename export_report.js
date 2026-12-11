const { chromium } = require('playwright');

// Helper to format dates as MM/DD/YYYY (standard for thedatabank ASP forms)
function formatDate(date) {
  const mm = String(date.getMonth() + 1).padStart(2, '0');
  const dd = String(date.getDate()).padStart(2, '0');
  const yyyy = date.getFullYear();
  return `${mm}/${dd}/${yyyy}`;
}

(async () => {
  const browser = await chromium.launch({ headless: true });
  const context = await browser.newContext({ acceptDownloads: true });
  const page = await context.newPage();

  try {
    // 1. Navigate to your www3 portal (redirects to Auth0 with a valid session state)
    await page.goto('https://www3.thedatabank.com/dbanksql/dashboard/landingpage-classic.asp', {
      waitUntil: 'networkidle'
    });

    // 2. Log in via Auth0
    const emailInput = page.locator('input[name="email"], input[name="username"], input[type="email"]').first();
    await emailInput.waitFor({ state: 'visible', timeout: 15000 });
    await emailInput.fill(process.env.DATABANK_USER);

    const passwordInput = page.locator('input[name="password"], input[type="password"]').first();
    await passwordInput.fill(process.env.DATABANK_PASS);

    await page.locator('button[type="submit"], button[name="submit"]').first().click();

    // Wait for Auth0 to redirect back to www3.thedatabank.com
    await page.waitForURL('**/www3.thedatabank.com/**', { timeout: 30000 });
    await page.waitForLoadState('networkidle');

    // 3. Go to the PowerMail Email Report page
    await page.goto('https://www3.thedatabank.com/dbanksql/ems-admin/powermail/Emailrpt.asp', {
      waitUntil: 'networkidle'
    });

    // 4. Set the dropdown menus by their visible labels
    // (Sender and Folder are left untouched / blank)
    await page.getByLabel(/Publication/i).selectOption({ label: 'Weekly Newsletter' });
    await page.getByLabel(/Campaign/i).selectOption({ label: 'Any campaign' });

    // 5. Calculate End Date (today) and Start Date (7 days ago)
    const today = new Date();
    const sevenDaysAgo = new Date();
    sevenDaysAgo.setDate(today.getDate() - 7);

    const startDateStr = formatDate(sevenDaysAgo);
    const endDateStr = formatDate(today);
    console.log(`Setting date range: ${startDateStr} to ${endDateStr}`);

    // Fill the start and end issue date fields
    // If these labels differ on Emailrpt.asp, inspect the two date boxes for their name/id
    const dateInputs = page.locator('input[type="text"][name*="date" i], input[type="text"][id*="date" i]');
    await dateInputs.nth(0).fill(startDateStr);
    await dateInputs.nth(1).fill(endDateStr);

    // Save a screenshot of the filled-out form before clicking export (helpful if debugging)
    await page.screenshot({ path: 'debug_screen.png', fullPage: true });

    // 6. Trigger the CSV download
    // Update the button text/selector below if your button says something slightly different
    const [download] = await Promise.all([
      page.waitForEvent('download', { timeout: 60000 }),
      page.locator('input[value*="CSV" i], button:has-text("CSV"), a:has-text("CSV"), input[value*="Export" i], button:has-text("Export")').first().click()
    ]);

    // 7. Save the CSV for the email step
    await download.saveAs('./newsletter_report.csv');
    console.log('Report downloaded successfully.');
  } catch (error) {
    console.error('Automation failed:', error);
    await page.screenshot({ path: 'debug_screen.png', fullPage: true });
    process.exit(1);
  } finally {
    await browser.close();
  }
})();

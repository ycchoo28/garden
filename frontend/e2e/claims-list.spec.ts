import { expect, test, type Page } from '@playwright/test';

import { signIn } from './fake-sign-in';
import { WEB_URL } from './urls';

const EMPLOYEE = 'marcus.lee@fernhill.example';

// Enough claims for three pages of 25. Their titles hold a stamp, so a search finds only this run's.
async function makeClaims(page: Page, stamp: string): Promise<void> {
  for (let number = 1; number <= 55; number += 1) {
    const created = await page.request.post('/api/claims', { data: { title: `${stamp} item ${number}` } });
    expect(created.status()).toBe(201);
  }
}

test('a long claim list has page numbers and a total, and keeps its filters', async ({ page }) => {
  const stamp = `Paging ${Date.now()}`;
  await signIn(page, EMPLOYEE, 'Marcus Lee');
  await makeClaims(page, stamp);
  await page.getByRole('link', { name: 'Claims' }).click();

  const filters = page.getByRole('search', { name: 'Filter claims' });
  const search = filters.getByLabel('Search title or claimant');
  const pages = page.getByRole('navigation', { name: 'Claim pages' });
  const claim = (number: number) => page.getByRole('link', { name: `${stamp} item ${number} ` });

  await search.fill(stamp);
  await filters.getByRole('button', { name: 'Apply' }).click();
  await expect(page.getByRole('status')).toHaveText('Showing 1-25 of 55 · Page 1 of 3');
  await expect(claim(55)).toBeVisible();

  // Jumping to a page keeps the filter.
  await pages.getByRole('button', { name: 'Page 3' }).click();
  await expect(page.getByRole('status')).toHaveText('Showing 51-55 of 55 · Page 3 of 3');
  await expect(claim(5)).toBeVisible();
  await expect(search).toHaveValue(stamp);
  await expect(page).toHaveURL(/[?&]page=3/);
  await expect(page).toHaveURL(/[?&]search=Paging/);

  // Going back from a claim returns to the same page of the same list.
  await claim(5).click();
  await expect(page.getByRole('heading', { name: `${stamp} item 5`, level: 1 })).toBeVisible();
  await page.goBack();
  await expect(page.getByRole('status')).toHaveText('Showing 51-55 of 55 · Page 3 of 3');

  // A changed filter shows the first page, and the other filter stays.
  await filters.getByLabel('Created from').fill('2000-01-01');
  await filters.getByRole('button', { name: 'Apply' }).click();
  await expect(page.getByRole('status')).toHaveText('Showing 1-25 of 55 · Page 1 of 3');
  await expect(search).toHaveValue(stamp);
  await expect(page).not.toHaveURL(/[?&]page=/);

  await pages.getByRole('button', { name: 'Next Page' }).click();
  await expect(page.getByRole('status')).toHaveText('Showing 26-50 of 55 · Page 2 of 3');
  await search.fill(`${stamp} item 1`);
  await filters.getByRole('button', { name: 'Apply' }).click();
  // Items 1 and 10 to 19.
  await expect(page.getByRole('status')).toHaveText('Showing 1-11 of 11 · Page 1 of 1');
  await expect(filters.getByLabel('Created from')).toHaveValue('2000-01-01');

  await filters.getByLabel('Created to').fill('2000-01-02');
  await filters.getByRole('button', { name: 'Apply' }).click();
  await expect(page.getByText('No claims match these filters.')).toBeVisible();

  // A link to a page that does not exist shows the last page that does.
  await page.goto(`${WEB_URL}/claims?search=${encodeURIComponent(stamp)}&page=99`);
  await expect(page.getByRole('status')).toHaveText('Showing 51-55 of 55 · Page 3 of 3');
  await expect(page).toHaveURL(/[?&]page=3$/);
});

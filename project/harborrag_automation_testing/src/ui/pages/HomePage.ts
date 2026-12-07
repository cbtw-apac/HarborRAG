import type { Locator, Page } from '@playwright/test';

export class HomePage {
  private readonly mainContent: Locator;

  constructor(private readonly page: Page) {
    this.mainContent = page.getByRole('main');
  }

  async goto(): Promise<void> {
    await this.page.goto('/');
  }

  getMainContent(): Locator {
    return this.mainContent;
  }
}

/* === GroupLe/MintManga bookmarks collector v6 ===
   Paste into DevTools Console (F12) on https://3.grouple.co/private/bookmarks

   v6 (simplified from v5):
     - Removed tag collection: tags are only visible to logged-in users on
       work pages, and fetching 715 pages one-by-one is too slow + flaky.
       Card 3 now shows top-10 genres + authors only.
     - Kept: retry pass for failed tabs, avatar capture, progress logging.

   WHAT IT COLLECTS (per bookmark):
     bookmark_id, title, type, url, current_chapter, rating,
     genres (from screenshot tooltip), status_code, status_label,
     work_status (Завершён/Онгоинг), page number

   OUTPUT: bookmarks_ALL.json with {username, avatar, total, items}
*/
(async function(){
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  const STANDARD_TABS = [
    ['WATCHING',          'В процессе'],
    ['USER_DEFINED',      'Пользовательская 1'],
    ['USER_DEFINED_TWO',  'Пользовательская 2'],
    ['USER_DEFINED_THREE','Пользовательская 3'],
    ['REVIEWING',         'Пересматриваю'],
    ['PLANED',            'В планах'],
    ['ON_HOLD',           'Отложено'],
    ['COMPLETED',         'Готово'],
    ['FAVORITE',          'Любимое'],
    ['DROPPED',           'Брошено'],
  ];

  // Discover real tab labels from page nav
  const tabLabels = {};
  for (const [code, fallback] of STANDARD_TABS) {
    const navEl = document.querySelector('.bookmark-nav-' + code);
    tabLabels[code] = navEl ? navEl.textContent.trim() : fallback;
  }
  console.log('Discovered tab labels:', tabLabels);

  // ============================================================
  // STEP 1 — AVATAR
  // ============================================================
  let avatar = null;
  let username = 'user';
  try {
    // username from page
    const nameEl = document.querySelector('.user-name, .username, [class*="user-name"]');
    if (nameEl) username = nameEl.textContent.trim();
    const titleMatch = document.title.match(/(.+?)\s*[-–—]/);
    if (titleMatch && titleMatch[1].trim() !== 'GroupLe') username = titleMatch[1].trim();

    // avatar: prefer the actual image src (works even cross-origin, we just store URL)
    const avImg = document.querySelector('img.user-avatar, .avatar img, img[alt^="avatar"]');
    if (avImg && avImg.src) {
      avatar = avImg.src;
      console.log('✓ Avatar URL captured:', avatar);
    }
  } catch(e) { console.warn('Avatar collection failed:', e.message); }

  // ============================================================
  // STEP 2 — BOOKMARKS (main loop + retry pass)
  // ============================================================
  const all = [];
  const seenIds = new Set();

  function parseCurrentPage(status_code, status_label, page) {
    const rows = document.querySelectorAll('table tr.bookmark-row');
    let added = 0;
    rows.forEach(r => {
      const bid = (r.id || '').replace('b','');
      if (!bid || seenIds.has(bid)) return;

      const titleLink = r.querySelector('td:nth-of-type(2) a.site-element, td:nth-of-type(2) a[title]');
      const title = titleLink ? (titleLink.getAttribute('title') || titleLink.textContent.trim()) : '';
      const url = titleLink ? titleLink.href : '';
      const typeBadge = r.querySelector('td:nth-of-type(2) .badge');
      const type = typeBadge ? typeBadge.textContent.trim() : '';
      const chapLink = r.querySelector('td a.chapter-link');
      const chap = chapLink ? chapLink.textContent.trim() : null;

      // RATING (5 stars → 0.0-5.0)
      const starsFill = r.querySelector('.bookmark-row-stars-fill');
      let rating = null;
      if (starsFill) {
        const m = (starsFill.getAttribute('style')||'').match(/width:\s*(\d+)%/);
        if (m) rating = Math.round(parseInt(m[1]) / 20 * 10) / 10;
      }

      // GENRES (from screenshot tooltip data-desc)
      const shot = r.querySelector('a.screenshot');
      const genres = shot ? (shot.getAttribute('data-desc') || '') : '';

      // WORK STATUS
      let work_status = null;
      if (titleLink) {
        const cellText = titleLink.closest('td').textContent;
        if (/Заверш[ёе]н|Выпуск заверш/.test(cellText)) work_status = 'Завершён';
        else if (/онгоинг|выходит/i.test(cellText)) work_status = 'Онгоинг';
      }

      seenIds.add(bid);
      all.push({
        bookmark_id: bid, title, type, url,
        current_chapter: chap, rating, genres,
        status_code, status_label, work_status, page
      });
      added++;
    });
    return added;
  }

  function getMaxPage() {
    const steps = [...document.querySelectorAll('.step')].map(s => parseInt(s.textContent)).filter(n => !isNaN(n));
    const onclicks = [...document.querySelectorAll('.step[onclick]')]
      .map(s => s.getAttribute('onclick').match(/changePage\((\d+)\)/))
      .filter(Boolean).map(m => parseInt(m[1]));
    return Math.max(1, ...steps, ...onclicks);
  }

  async function fetchPageWithRetry(page) {
    for (let attempt = 1; attempt <= 4; attempt++) {
      try {
        rm_h.mainBookmarksList.changePage(page);
        await sleep(1500 + attempt * 500);
        return {ok: true};
      } catch(e) {
        if (attempt === 4) return {ok: false, error: e.message};
        await sleep(attempt * 2000);
      }
    }
    return {ok: false};
  }

  async function switchTabWithRetry(code, label, maxAttempts) {
    for (let attempt = 1; attempt <= maxAttempts; attempt++) {
      try {
        rm_h.mainBookmarksList.changeStatusTab(code);
        await sleep(2500 + attempt * 800);
        const activeNav = document.querySelector('.toggle-bookmark-status.active');
        const activeLabel = activeNav ? activeNav.textContent.trim() : '';
        if (activeLabel === label || activeNav?.classList.contains('bookmark-nav-' + code)) {
          const rowCount = document.querySelectorAll('table tr.bookmark-row').length;
          if (rowCount > 0) return {ok: true};
        }
        if (attempt < maxAttempts) {
          console.warn(`    [attempt ${attempt}/${maxAttempts}] '${label}' not ready, waiting...`);
          await sleep(2000);
        }
      } catch(e) {
        console.warn(`    [attempt ${attempt}/${maxAttempts}] changeStatusTab threw: ${e.message}`);
        if (attempt < maxAttempts) await sleep(attempt * 2000);
        else return {ok: false, error: e.message};
      }
    }
    return {ok: false};
  }

  async function collectTab(code, label) {
    const sw = await switchTabWithRetry(code, label, 4);
    if (!sw.ok) {
      console.warn(`  ✗ could not switch to '${label}'`);
      return 0;
    }
    const maxPage = getMaxPage();
    let tabCount = 0;
    for (let page = 1; page <= maxPage + 1; page++) {
      const res = await fetchPageWithRetry(page);
      if (!res.ok) {
        console.warn(`  page ${page} failed after retries — stopping tab '${label}'`);
        break;
      }
      const added = parseCurrentPage(code, label, page);
      if (added === 0 && page > maxPage) break;
      tabCount += added;
    }
    console.log(`  → '${label}': ${tabCount} bookmarks`);
    return tabCount;
  }

  // MAIN PASS
  const failedTabs = [];
  let tabIdx = 0;
  for (const [code, fallbackLabel] of STANDARD_TABS) {
    tabIdx++;
    const label = tabLabels[code];
    console.log(`\n[tab ${tabIdx}/${STANDARD_TABS.length}] ${label} (${code})`);
    const count = await collectTab(code, label);
    if (count === 0) {
      console.warn(`  ⚠ '${label}' yielded 0 — will retry in pass 2`);
      failedTabs.push([code, label]);
    }
  }

  // RETRY PASS
  if (failedTabs.length > 0) {
    console.log(`\n=== RETRY PASS: ${failedTabs.length} tab(s) ===`);
    for (const [code, label] of failedTabs) {
      console.log(`\n[retry] ${label} (${code})`);
      await sleep(3000);
      await collectTab(code, label);
    }
  }

  // dedup
  const dedup = all.filter((it, i, arr) => arr.findIndex(x => x.bookmark_id === it.bookmark_id) === i);

  // ============================================================
  // SAVE
  // ============================================================
  const payload = { username, avatar, total: dedup.length, items: dedup };
  const blob = new Blob([JSON.stringify(payload, null, 2)], {type:'application/json'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'bookmarks_ALL.json';
  a.click();

  // Summary
  const byStatus = {};
  dedup.forEach(it => { byStatus[it.status_label||'?'] = (byStatus[it.status_label||'?']||0) + 1; });
  console.log('\n=== DONE ===');
  console.log('Total bookmarks:', dedup.length);
  console.log('By status tab:', byStatus);
  console.log('Avatar:', avatar ? 'captured' : 'not found');
  console.log('File bookmarks_ALL.json downloaded.');

  // Sanity check against site total
  try {
    rm_h.mainBookmarksList.changeStatusTab('ALL');
    await sleep(2000);
    const allCountEl = document.querySelector('.total-elements, .bookmark-count, [class*="count"]');
    if (allCountEl) {
      const m = (allCountEl.textContent || '').match(/(\d+)/);
      if (m) {
        const expected = parseInt(m[1]);
        console.log(`Expected total (site): ${expected}`);
        if (dedup.length < expected) {
          console.warn(`⚠ MISSING ${expected - dedup.length}! Re-run the script to retry failed tabs.`);
        } else {
          console.log('✓ All bookmarks captured.');
        }
      }
    }
  } catch(e) {}
})();

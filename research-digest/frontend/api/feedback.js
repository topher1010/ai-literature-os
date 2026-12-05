// Vercel Serverless Function: /api/feedback (RETIRED 2026-10-12).
//
// The multi-select "Save Papers" flow was replaced by one-click /api/save
// (see frontend/README.md, "Saving a paper"). This route stays registered so an
// old browser tab gets a clear JSON 410 instead of Vercel's HTML 404. It does
// no auth and touches no data. Its former merge-upsert reset `status`,
// `selected_date`, and `full_summary` on re-save and must not come back.

'use strict';

module.exports = async (req, res) => {
  return res.status(410).json({
    error: 'Gone',
    message: 'The multi-select save flow was retired on 2026-10-12. Reload the page; saving now uses /api/save.',
  });
};

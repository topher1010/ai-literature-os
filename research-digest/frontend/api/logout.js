// Vercel Serverless Function: POST /api/logout
module.exports = (req, res) => {
  if (req.method !== 'POST') {
    res.status(405).json({ error: 'Method not allowed' });
    return;
  }
  res.setHeader('Set-Cookie', [
    'digest-auth=; Path=/; HttpOnly; Secure; SameSite=Strict; Max-Age=0',
    'digest-admin=; Path=/; Secure; SameSite=Strict; Max-Age=0'
  ]);
  res.status(200).json({ ok: true });
};

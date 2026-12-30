# Things to know

This is information, not guidance. How you use the system is up to you.

**LLMs hallucinate.** Every search hit, summary, synthesis, and tag in this system passes through an LLM at some point. Claims that sound confident often aren't. PaperQA2's passage-level citations help: verify the quoted text says what the synthesis says it says. The scientist using the system is responsible for every claim that ends up in a grant, paper, or talk; the system is a faster way to find and organize evidence, not a way to outsource interpretation.

**NIH and most journals do not want LLM-generated content** in grant applications or manuscripts. Policies vary and evolve, and what counts as "AI use" disclosure differs by venue. If you use synthesis outputs from this system while preparing an NIH submission or a journal manuscript, check the current policy for your target before submission. The system itself does not enforce any of this.

**This system is built for public information.** It sends paper text to OpenRouter (embeddings, and PaperQA2 synthesis with Anthropic models), Anthropic through the Claude CLI (tagging, cluster labels, digest scoring, the librarian), and fetches from NCBI, Europe PMC, bioRxiv and NIH RePORTER. The research digest stores its data in Supabase and serves it from Vercel (see the next section for what is public). All of these are third-party services. **Do not put unpublished manuscripts under embargo, peer-review papers you've been assigned, IRB-protected human-subjects data, HIPAA-protected clinical data, or any other sensitive content into the vault as shipped.** Any other unpublished manuscript belongs there only if its text may be shared with these companies: every author agrees, and no embargo, journal rule or agreement forbids it. If you need more than that, swap in a local LLM workflow (Ollama, [PaperQA2 with a local model](https://github.com/Future-House/paper-qa)) before adding the data.

**The research digest site is public, except for admin actions.** Anyone with the address can read all of this, on the pages or directly from the database with the key that is in the page:

- every scored paper and grant, with scores, summaries and the reason it matches your work
- the names of your searches (each paper and grant carries the search that found it)
- which weeks you marked as reviewed and which grants you flagged
- your saved papers, when you saved them, and whether they are queued for or already in your vault

Together these show what you work on and what you plan. Not public: the `notes` field and other internal fields of saved papers, the log of your save clicks, and topic suggestions. If that is too much, put the whole site behind a login before you publish it, so that strangers get neither the pages nor the key, or do not run the digest.

**Paper text is untrusted input.** An abstract or a web page can contain instructions aimed at an AI. The scheduled LLM steps here run with zero tools or a short allowlist so that such text has nothing to act with; [`unattended-claude.md`](unattended-claude.md) explains how. Interactive sessions with broad tools do not have that protection.

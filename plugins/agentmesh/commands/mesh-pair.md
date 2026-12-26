---
description: Walk through pairing with another AgentMesh node, verifying key fingerprints. You run the commands; Claude only guides.
argument-hint: "[invite link, peer URL, pending peer id, or invite]"
disable-model-invocation: true
---

Guide the user through pairing their AgentMesh node with another one. Pairing
decides whom the user trusts, so **the user runs every command that changes
trust**. You may call the read-only tools `mesh_status` and `mesh_discover`, but
you must NOT run `agentmesh connect`, `approve`, `reject`, `allow` or `remove`,
whether through Bash or any other tool. Print them for the user instead.

Argument (may be empty): `$ARGUMENTS`

Steps:

1. Call `mesh_status`. If the node is not running, say to start it first with
   `agentmesh serve` (in its own terminal), and continue with the explanation.

2. Show the user **their own key fingerprint** from `mesh_status`, in full, and
   explain: the other owner needs it to check they are really talking to this
   machine. Share it over a channel where you know who you are talking to: in
   person, a phone or video call, or a signed message. A message on the same
   network you are pairing over does not count.

3. Depending on the argument:

   - **An `agentmesh://invite?` link** (someone sent the user an invite): give
     them this command to run, with the link in single quotes:

     ```bash
     agentmesh connect '<LINK>'
     ```

     Explain: the link carries the other owner's key fingerprint, so the command
     refuses any other key, and its one-time code pairs them without a manual
     approve. It only works once and expires.

   - **The word `invite`** (the user wants to invite someone): give them
     `agentmesh invite --allow <skills> --expires 15m` to run, and explain that
     they should send the link privately, that whoever uses it first is paired,
     and that `agentmesh invites --revoke <id>` cancels it.

   - **An `https://` URL** (the user is connecting to someone): tell them to get
     the other owner's fingerprint the same trusted way (the other owner runs
     `agentmesh fingerprint`), then give them this command to run, with the URL
     filled in:

     ```bash
     agentmesh connect <URL> --fingerprint "<THEIR FINGERPRINT>" --note "<who you are>"
     ```

     Explain: if the key does not match, the command aborts before sending
     anything. Without `--fingerprint`, the first key seen is trusted (like SSH),
     which an attacker on the network could exploit. Then the other owner must
     approve the request on their side.

   - **A peer id** (someone asked to connect to the user): call `mesh_status`
     and confirm there is a pending request. Tell the user to run
     `agentmesh requests` to see the key that peer presented, and to compare it,
     character by character, with the fingerprint the other owner gives them
     over a trusted channel. Only if it matches:

     ```bash
     agentmesh approve <PEER ID>
     ```

     If it does not match, or they don't know who it is:

     ```bash
     agentmesh reject <PEER ID>
     ```

   - **Empty**: call `mesh_discover` and list the nodes it returns (id, name,
     URL, claimed fingerprint), stating clearly that these are **unverified**
     announcements: anyone on the network can claim any name. Ask which one they
     want, then continue as for a URL.

4. After pairing, suggest limiting what the peer may run on this node, since by
   default it may use every public skill (including `agent.ask` and the `llm.*`
   skills, if enabled):

   ```bash
   agentmesh allow <PEER ID> echo,text.stats
   ```

5. Finish by saying they can check the result with `/mesh-status`. In Claude
   Code they can run any of the commands above here by prefixing it with `!`.

# From the invitation to the first recovery plan

> **Status: tested on one computer with simulated services only (level 2 of [five](validation.md#levels)).** No customer went through this yet. A test takes three people in a real browser from the first login to the applied plan (`tests/test_server_journey.py`), on a local server and with the people already entered. The operator's commands, the time of only reading and the end have tests of their own.

This is the way of a new customer on a [Dexraflow server](server.md) that somebody runs for them. It names who does what, because on purpose nobody can do everything alone.

| Who | What they need |
|---|---|
| **The operator of the server** | access to the server's commands. Lets the customer in, and says where may be written and who approves |
| **The customer's admin** | a login, the keys of n8n and lemlist, and the right to install an app at HubSpot |
| **The customer's approver** | a login, their own computer with Python 3.10 or newer and OpenSSH, and a signing key of their own. Best somebody else than the admin |

**A new server writes nothing.** Until all [fifteen security requirements](security.md) are recorded for it, it finds and plans, and refuses to apply. The console says so on every plan. So steps 1 to 8 can be done safely with real tools, and step 9 comes later.

## Before the first day

The two sides settle these, not in an email that others can read:

- Which workflow of n8n, and what has to be true after it ran: a contact, its owner, a task, an email campaign.
- The address of n8n. It has to be reachable from the internet over https, with a name. When a firewall protects it, the customer lets one more address in. All requests of Dexraflow come from that one, and the operator names it.
- Who is admin, who is operator, who is approver.
- The account at HubSpot, and the team at lemlist when it is part of it. Slack cannot be connected on a server for others.

## 1. The invitation

The operator allows projects by invite, once for the whole server, and makes an invite for this customer:

```
dexraflow-server signup invite
dexraflow-server invite "for Example, asked by Jo Placeholder" --days 7
```

The invite is shown once. It makes **one** project, and ends after the days that were given.

The operator also makes a login for each person of the customer at the login service, which sends them an email to choose their password. Then the operator sends the admin the address of the console, and the invite on another way, for example on the phone.

## 2. The first login, and the project

The admin opens the console, `https://app.example.com/console/`, and chooses **Sign in**. The login is the one of the operator's login service. A second factor is asked for there, not by Dexraflow.

Whoever is in no project yet sees **Create a project**. They fill in the *Name of the project* and the *Invite code*, and press **Create the project**. From then on they are its admin, and the page **Connections** opens. The **Overview** shows *First steps*: connect n8n, connect HubSpot, store a policy.

**Tell the operator the number of the project.** It stands on the page **People and keys**. The operator needs it in every command below, where it is `1`.

| What it says | What it means |
|---|---|
| "A new project needs an invite, and this one is missing, over or used" | Ask for a new one. Each makes one project |
| "You are not in a project, and projects cannot be made here" | The operator has not switched `signup invite` on, or a colleague should add you to their project |

## 3. The others of the customer

An admin cannot add people. If they could, whoever takes over the admin's login could make themselves an approver.

1. Each colleague signs in once at the console. They see that they are in no project yet, and that is right.
2. The operator opens the list of users at the login service and copies what identifies this person there. It is called *user id* or *subject*, and looks like `auth0|65f1c0...`.
3. The approver makes a key for signing on their own computer, with a passphrase, and sends only the file that ends in `.pub`:

   ```
   ssh-keygen -t ed25519 -f ~/.ssh/dexraflow_approver
   ```

4. The operator calls the approver, on a number they knew before. Both print the short form of the key, and the approver reads out what stands after `SHA256:`. It has to be the same. Whoever could exchange this file on its way could approve.

   ```
   ssh-keygen -lf ~/.ssh/dexraflow_approver.pub
   ```

   Then the operator enters both people. The address after `--issuer` has to be exactly the one of the login service, with the `/` at its end when it has one:

   ```
   dexraflow-server person 1 "Jo Placeholder" --issuer https://login.example.com/ --subject "auth0|1111" --role viewer --role operator
   dexraflow-server person 1 "Sam Sample" --issuer https://login.example.com/ --subject "auth0|2222" --role viewer --role approver --signing-key dexraflow_approver.pub
   ```

5. **Another person** puts the approver on the worker's own list (`dexraflow-server approver 1 <number of the person> --signing-key dexraflow_approver.pub`). An approval counts only when both lists have the same key.
6. When nobody should approve what they asked for themselves: `dexraflow-server four-eyes 1 on`.

## 4. An API key

Only programs need one: a script, or n8n itself when it should tell Dexraflow that something failed. People use their login.

In the console under **People and keys**, *Make a key*: a name, the roles, and the days until it ends (90 when nothing is said, 365 at most). Then **Make the key**. It is shown **once**: put it into the place where your program keeps its secrets, and press **I have it**.

- A key can only have roles that its maker has. A key can never approve.
- Give it as few roles as it needs. `viewer` reads, `operator` asks for plans and applies what a person approved, and `events` can only say that an execution ended. That is the one for n8n itself: [how it says so](server.md#failures-are-found-without-anybody-asking).
- **Turn it off** in the same list. It counts at once, and what it had started ends before the next lead.

```python
import os
from dexraflow.client import Dexraflow

dx = Dexraflow("https://api.example.com", api_key=os.environ["DEXRAFLOW_API_KEY"])
print([(c["service"], c["confirmed"]) for c in dx.connections.list()])
```

## 5. Connect the tools

Under **Connections**. A key is locked when it arrives, only the worker can open it, and nobody sees it again.

| Tool | What to fill in | What the key may do |
|---|---|---|
| **n8n** | *Address of its API*, like `https://n8n.example.com/api/v1`, and a key from n8n under Settings, n8n API | Dexraflow only reads. When n8n lets you choose what the key may do (*scopes*): read executions and workflows |
| **HubSpot** | **Connect with HubSpot's login**. You log in there, choose the account, and come back. Then compare the number under *Is this your HubSpot account?* and press **Yes, connect this account** | Read and write contacts, read owners. HubSpot shows that before you agree, and its words cover more than Dexraflow uses: writing contacts includes deleting them there, and Dexraflow never does. It also warns that it has not reviewed this app, and you have to accept that. You need to be a Super Admin there, or have the right App Marketplace Access |
| **lemlist** | *Id of the team*, which begins with `tea_`, and an API key | lemlist has no key that only reads |

Press **Check it now** for each. The worker opens the account and writes nothing. *The key opened the account* is what you want to see. From then on this account belongs to your project, and no other customer of this server can connect it.

**What failed before a tool was connected is not proposed.** Nobody here knows what was done about it since.

The operator has to say where Dexraflow may write. Without that every plan ends with a refusal:

```
dexraflow-server allow 1 hubspot 12345678
```

## 6. The policy

A policy says for one workflow what has to be true after an execution, and what may be corrected. Under **Policies**, *Write a policy*. Begin with an example: [one lead in each execution](../../examples/recovery/full-handoff.yaml), or [several leads in one](../../examples/recovery/batch-handoff.yaml). [What each line means](README.md). Change these to yours:

- the id of the workflow, which is the last part of its address in n8n
- the names of the steps, letter by letter as in n8n
- the fields, the owners and their numbers at HubSpot, and the campaign
- `correlation`, the value that tells one lead from another
- `max_batch_size`. **With `1`, an execution with several leads is left to a person**, and nothing is proposed for it

1. **Begin with `mode: read_only`.** Then Dexraflow looks by itself and says what it finds. It makes no plan by itself, and a plan that somebody asks for cannot be approved.
2. **Check it** names each mistake with its line. Nothing is stored by that.
3. **Store it.** Every stored text is a version. A new version closes the open plans of the old one, and the page says how many before you agree.

**An empty overview is not yet good news.** With a wrong id of the workflow it is empty too. So take an execution that you know failed, open **Look at an execution**, and press **Only look**. It has to find what you know.

Then let it look for some days. *The last look of each policy* on the overview says what it found. Compare that with what you know yourself: does it find what really failed, and nothing else? Then set `mode: approval_required`.

## 7. The first plan

After a failure in n8n a plan is there within about 15 minutes. To see one at once, an operator opens **Look at an execution**, takes the *Number of the execution in n8n* (the last part of its address there), and presses **Only look**, which proposes nothing, or **Look, and make a plan**.

Several leads of one execution are a batch, `RB-7`. One lead is a plan, `RP-12`. **A plan can be approved for 24 hours.** After that, ask for a new one in the same place.

## 8. Review it

Everybody in the project can open the plan. Read these, under the names they have on the page:

| | On a batch | On a plan for one lead |
|---|---|---|
| **The exact change**: each field, before and after. Is it the right person, and the right owner? | yes | yes |
| **What already worked, and is not repeated** | | yes |
| **What a change can set off**: a new task or owner can start a workflow of HubSpot | *What each kind of change can set off* | *Side effects*, at each change |
| **Leads without a plan, and why**. These need a person | yes | |
| **Not fixed by these plans**, and **To fix in n8n for good**. Until that is done, the next lead fails too | yes | yes |

Is it wrong? An approver presses **Reject**. Nothing was written, and nothing will be.

On a server that writes nothing yet, this is where it ends. Correct the lead by hand. The plan stays on the overview until its 24 hours are over, or until an approver rejects it. **Write down for each plan whether you would have approved it.** That is what the time of only reading is for.

## 9. Approve and apply, when the server may write

Nobody can approve in the browser. The page shows the command. The approver runs it on their own computer:

```
pip install "git+https://github.com/dexraflow/dexraflow.git"
dexraflow login --server https://api.example.com
dexraflow recovery approve RB-7 --remote
```

It shows the same changes again and asks. It signs with `~/.ssh/dexraflow_approver` from step 3, and names the file before it asks. When the key that is registered here is another one, add `--signing-key` and its place. The key signs exactly this plan, for this server and this customer. An approval ends after the minutes that the policy names under `approval_expiry_minutes`, 30 when it names none. When anything changed since, the plan is not applied, and a new one is needed.

Then an operator presses **Apply what was approved**. Right before each lead everything is read again. **A finished job does not mean that every lead is recovered**: look at *How the leads stand*.

Begin with one lead. Then a batch of a few.

## When something is wrong

| What you see | What to do |
|---|---|
| *This project has no approver yet* | Step 3, points 3 to 5 |
| *was not opened with its key yet* | **Check it now** at the connection, and read what the job says |
| *The service does not accept this login any more* | The key was turned off or the login taken back. Connect it again |
| *uncertain*, or *unresolved* | It was sent and nobody could see whether it arrived. Look into HubSpot or lemlist yourself. Dexraflow does not send it a second time. It stays on the overview until a look finds it right, or until somebody decides about a plan with the same change after that. For a new task, campaign lead or message there is never one, and [in some other cases](server.md) neither: then it stays until a look finds all right, or for 90 days |
| A key was seen by somebody else | Turn it off at the tool first, then here |
| Everything has to stop | The operator: `dexraflow-server pause 1`. A batch ends after the lead it is at, or before the first change of that lead |

## The end

In this order:

1. An admin presses **Disconnect** at each tool. For HubSpot the login is withdrawn there too: wait until **Jobs** says that this is done. When it could not be done, remove Dexraflow in HubSpot, under Settings, Connected Apps.
2. The operator takes each approver off the worker's list: `dexraflow-server approver 1 <number of the person> --remove`.
3. The operator deletes the project: `dexraflow-server remove-customer 1 --yes-delete "Example"`.
4. The customer turns off the keys that they had made at n8n and lemlist.

# The fifteen security requirements of the server

> **Status: tested with simulated services only (level 2 of [five](validation.md#levels)).** No customer uses this server, nobody outside of the project has audited it, and it never ran in a cloud.
> A passed test here says that the code does what the test asks. It does not say that a server in production is safe.

All fifteen are required before Dexraflow writes to the services of a first customer, and [the server sees to that itself](#the-lock-on-writing). The table says for each one how it is built, which tests hold it, and what no test on one computer can show.
The names are those of the tests in [`tests/`](../../tests). A test checks that each one exists (`tests/test_security_record.py`).

| # | Requirement | On one computer | Still to show |
|---|---|---|---|
| [S1](#s1-customers-cannot-reach-each-other) | Customers cannot reach each other | tested | nothing that needs a cloud |
| [S2](#s2-keys-are-encrypted-and-only-the-worker-opens-them) | Keys are encrypted, and only the worker opens them | tested, the key service of AWS with a stand-in | the real key service, and the rights of the two roles |
| [S3](#s3-no-key-in-a-log-answer-error-job-or-table) | No key in a log, answer, error, job or table | tested | the logs of the cloud |
| [S4](#s4-only-a-signed-in-approver-approves) | Only a signed-in approver approves | tested with a made-up login service | a real login service |
| [S5](#s5-a-key-or-person-is-turned-off-at-once) | A key or person is turned off at once | tested | nothing that needs a cloud |
| [S6](#s6-n8n-only-at-public-addresses) | n8n only at public addresses | the proxy is tested | **that the worker has no other way out** |
| [S7](#s7-an-n8n-address-belongs-to-one-company) | An n8n address belongs to one company | tested | who confirms that two projects are one company |
| [S8](#s8-connecting-hubspot) | Connecting HubSpot only in the browser of the admin who began it | tested with a made-up HubSpot | a login at the real HubSpot |
| [S9](#s9-where-the-values-of-leads-are) | Values of leads only in plans, operations and results | tested | the logs and backups of the cloud |
| [S10](#s10-limits) | Limits for each customer | tested | the limits of the load balancer |
| [S11](#s11-the-audit-log-only-grows) | The audit log only grows, and is copied | tested, the store of the copy with a stand-in | the lock of the real store |
| [S12](#s12-encrypted-on-the-way-and-at-rest) | Encrypted on the way and at rest, backups too | connections and one restore are tested | **encryption at rest, backups and a failover** |
| [S13](#s13-texts-that-cannot-do-anything) | Control and invisible characters are shown, not carried out | tested | nothing that needs a cloud |
| [S14](#s14-test-and-production-are-apart) | Test and production are apart | tested | two real environments |
| [S15](#s15-the-server-cannot-approve-by-itself) | The server cannot approve by itself | tested | the lock of the real store, and that two people change the list |

## The lock on writing

A server for customers writes nothing until a record says, for this very server, who showed each of the fifteen on which day, and where the proof is. The worker reads it by itself before each change. [How to keep it](server.md#the-lock-on-writing).
The last column above is what has to be shown there. The lock checks that the record is whole, not that it is true.

**The lock does not notice that a server has changed.** The record names the number of the server, and nothing about what is under it. After a move to another database service, account, region, key service or store, and after an upgrade that touches one of the fifteen,
take the record away first and show the affected ones again. The same after a restore: the old record goes on fitting.

- `test_server_lock.py`: `test_without_a_record_nothing_is_written_whatever_the_api_and_the_database_say`, `test_the_worker_opens_nothing_for_writing`, `test_a_record_that_goes_away_in_the_middle_of_a_batch_stops_it`, `test_a_record_that_goes_away_right_before_the_request`, `test_a_record_that_cannot_be_read_is_asked_again`, `test_a_record_that_cannot_be_read_right_before_a_change_ends_nothing`, `test_a_record_that_can_never_be_read_right_before_a_change_comes_to_an_end`, `test_a_record_that_is_not_right_says_what_is_wrong`, `test_what_was_interrupted_is_read_back_under_the_lock`, `test_after_a_restore_an_old_record_opens_nothing_by_itself`

## S1: customers cannot reach each other

Every row has its customer in its key, the program sets the customer for each transaction, and PostgreSQL's row security refuses everything else. The database users of the server cannot switch that off.

- `test_server_security.py`: `test_s1_a_customer_gets_nothing_of_another_one`, `test_s1_the_database_holds_when_the_program_forgets_the_customer`, `test_s1_a_worker_never_opens_the_keys_of_another_customer`
- `test_server_ledger.py`: `test_customers_do_not_see_each_other_in_any_table`, `test_the_database_alone_keeps_customers_apart`, `test_a_user_for_whom_the_walls_do_not_hold_is_refused`
- `test_server_schema.py`: `test_every_table_with_a_customer_has_a_wall`, `test_no_function_is_open_to_everybody`, `test_the_way_out_and_the_copy_can_do_nothing_else`
- `test_server_projects.py`: `test_nothing_of_another_customer`; `test_server_reads.py`: `test_another_customer_sees_nothing_of_it`

Numbers of people are counted over all customers, so somebody can guess from theirs how many there are.

## S2: keys are encrypted, and only the worker opens them

Each key is locked with a data key of its own, bound to customer, service and address. The API holds the half that locks. On AWS the data keys come from the key service (KMS), and the API does not start when it finds that it may open one.

- `test_server_security.py`: `test_s2_the_api_can_store_a_key_and_not_read_it`, `test_s2_a_key_does_not_open_for_another_customer_service_or_address`, `test_s2_a_connection_whose_address_was_changed_in_the_database_sends_nothing`
- `test_server_vault.py`: `test_a_text_from_the_key_service_does_not_open_for_anybody_else`, `test_the_text_itself_is_bound_too_not_only_its_data_key`, `test_a_changed_or_cut_text_and_the_wrong_key_open_nothing`, `test_the_api_does_not_start_with_the_workers_key`, `test_the_api_does_not_start_when_aws_lets_it_open_keys`
- `test_server_connections.py`: `test_reseal_locks_everything_of_one_customer_with_the_new_key`, `test_reseal_never_locks_with_another_key_than_the_one_that_counts`, `test_reseal_does_not_say_that_all_is_well_when_the_key_is_another_one`, `test_one_key_of_the_key_service_is_not_exchanged_for_another`

## S3: no key in a log, answer, error, job or table

- `test_server_security.py`: `test_s3_no_key_is_in_an_answer_a_table_the_journal_or_a_log`
- `test_server_hubspot.py`: `test_no_code_token_or_secret_is_in_a_log_a_table_an_answer_or_an_error`, `test_a_grant_and_a_broken_connection_do_not_show_their_secrets`
- `test_server_attacks.py`: `test_a_secret_stays_hidden_in_its_own_job_also_in_threads`, `test_a_mistyped_database_address_shows_no_password`, `test_no_password_of_this_computer_goes_to_a_service`
- `test_server_web.py`: `test_nothing_of_the_login_is_kept`; `test_server_connections.py`: `test_a_key_that_could_not_be_hidden_is_not_taken`

`dexraflow-server key` prints a new API key once. In a cloud the output of a command is kept in a log, so make keys in the console there.

## S4: only a signed-in approver approves

- `test_server_security.py`: `test_s4_only_a_signed_in_approver_approves`, `test_s4_nobody_can_give_themselves_a_role`, `test_s4_whoever_asked_cannot_approve_where_two_people_are_wanted`
- `test_server_web.py`: `test_nobody_approves_in_the_browser`, `test_a_state_is_good_once_and_in_one_browser`, `test_an_id_token_that_nobody_signed`, `test_a_session_that_was_there_before_the_login_is_worth_nothing`, `test_a_stolen_cookie_is_worth_nothing_after_the_logout`, `test_another_page_cannot_use_the_session`, `test_a_session_ends_when_nobody_uses_it_and_after_twelve_hours`
- `test_server_projects.py`: `test_a_key_has_no_more_than_its_person`; `test_server_console.py`: `test_there_is_no_way_to_approve_here`
- `test_server_console_truth.py`: `test_the_server_refuses_what_a_tab_of_somebody_else_asks`, `test_what_was_pressed_for_one_project_is_not_done_in_another`, `test_the_text_is_not_shown_to_whoever_signs_in_next`; `test_server_journey.py`: `test_three_people_from_the_first_login_to_the_last`

That whoever asked for a plan may not approve it (`four-eyes`) is checked by the API alone. The signature of an approver is checked by the worker.

## S5: a key or person is turned off at once

What takes something away is written to the journal first, outside of the database.

- `test_server_security.py`: `test_s5_a_key_that_is_turned_off_stops_its_job_before_the_next_lead`, `test_s5_a_person_who_is_turned_off_can_do_nothing_and_their_approvals_are_gone`, `test_s5_an_approver_who_leaves_the_workers_list_counts_no_more`
- `test_server_admin.py`: `test_what_takes_something_away_is_in_the_journal_and_the_audit_log`, `test_what_an_admin_takes_away_in_the_api_is_noted_first_too`, `test_a_person_who_is_off_has_no_session_left`, `test_a_job_ends_when_its_person_loses_the_role`
- `test_server_web.py`: `test_a_person_who_is_turned_off_or_loses_a_role_in_the_middle`, `test_a_key_that_is_turned_off_is_a_stranger_again`

A request that has left cannot be called back. The next one is not sent.

## S6: n8n only at public addresses

The proxy looks up the name, refuses what is not public and connects to exactly what it checked. It opens the services of Dexraflow and the n8n servers that a customer connected, only on port 443.

- `test_server_egress.py`: `test_what_is_not_public_is_not_reached`, `test_one_private_answer_among_public_ones_is_enough_to_refuse`, `test_a_name_that_changes_its_target_leads_only_to_what_was_checked`, `test_other_names_ports_numbers_and_plain_http_are_refused`, `test_an_endless_or_silent_answer_ends`, `test_no_connector_follows_a_redirect`, `test_the_workers_door_opens_what_a_customer_connected_and_nothing_else`, `test_the_apis_door_leads_to_logins_only`
- `test_server_run.py`, with the real programs: `test_the_doors_of_the_real_proxy`, `test_a_worker_without_its_door_reaches_nothing`, `test_a_name_that_changes_its_target_is_followed_by_nobody`
- `test_server_connections.py`: `test_the_worker_refuses_an_address_even_when_the_database_says_so`

**That the worker has no other way out is a matter of its network, and not shown by any test here.** The files that set up AWS are kept outside of this repository, describe that network, and nobody has deployed them. Small amounts of data could still leave through the lookup of names.

## S7: an n8n address belongs to one company

- `test_server_security.py`: `test_s7_an_account_belongs_to_one_customer`
- `test_server_connections.py`: `test_an_n8n_of_somebody_else_is_refused_before_any_request`, `test_projects_of_one_company_can_share_their_n8n`
- `test_server_schema.py`: `test_only_projects_of_one_company_share_an_n8n`; `test_server_attacks.py`: `test_a_key_that_opens_nothing_claims_nothing`

That two projects are one company is written by the operator (`dexraflow-server company`). How they find out is up to them.

## S8: connecting HubSpot

- `test_server_hubspot.py`: `test_s8_a_link_finished_in_another_browser_connects_nothing`, `test_s8_another_person_customer_or_session_cannot_say_yes`, `test_s8_a_login_counts_once_and_not_for_long`, `test_the_account_that_is_confirmed_is_the_one_that_was_opened`, `test_an_account_of_another_customer_is_refused_before_anything_is_sent`, `test_removing_hubspot_ends_the_login_there_too`, `test_a_withdrawal_whose_workers_die_ends_with_the_login_forgotten`, `test_the_end_of_a_withdrawal_that_could_not_be_noted_does_not_say_that_somebody_connected_again`
- `test_server_schema.py`: `test_what_was_opened_in_the_browser_is_taken_by_the_same_person_and_session`

HubSpot gives one token for reading and writing. Access that was already given out can live up to 30 minutes after a login was removed.

## S9: where the values of leads are

- `test_server_security.py`: `test_s9_lead_values_are_in_plans_and_results_only_and_go_with_a_purge`, `test_s9_a_purge_touches_one_customer_and_nothing_recent`
- `test_server_daily.py`: `test_an_interrupted_plan_does_not_keep_its_values_for_ever`, `test_a_forgotten_contact_leaves_no_value_and_is_still_not_done_twice`, `test_a_value_that_the_database_cannot_open_does_not_stop_forgetting`, `test_a_job_that_still_reads_the_contact_is_named`
- `test_server_restore.py`: `test_what_the_journal_knows_is_repeated_and_everything_is_held`
- `test_server_attacks.py`: `test_the_log_holds_no_address_of_a_lead`; `test_server_reads.py`: `test_the_list_of_jobs_holds_no_value_of_a_lead`

The number of a contact and a hash of its address stay, because they prevent that something is done twice. Whether that hash counts as personal data needs a legal opinion before there are real leads.

## S10: limits

- `test_server_security.py`: `test_s10_a_customer_who_floods_hinders_nobody_else`, `test_s10_waiting_jobs_and_sizes_have_a_limit`
- `test_server_web.py`: `test_a_customer_is_served_while_strangers_flood`, `test_how_many_requests_of_one_customer_are_here_at_once`, `test_who_sends_slowly_keeps_out_only_others_who_send`, `test_what_was_turned_off_cannot_use_up_its_customers_limit`, `test_a_sender_who_guesses_is_stopped_before_the_database_is_asked`, `test_a_request_of_a_stranger_who_sends_too_much_is_not_even_read`, `test_the_senders_address_is_believed_from_our_own_proxy_only`
- `test_server_review.py`: `test_a_policy_with_long_or_very_many_names_is_refused_quickly`; `test_server_attacks.py`: `test_a_small_answer_that_unpacks_to_a_large_one_is_refused`
- `test_server_run.py`, with the real program: `test_neither_a_customer_nor_a_stranger_can_fill_the_connections`, `test_who_does_not_read_an_answer_is_cut_off`, `test_in_a_flood_the_health_check_still_gets_its_answer`
- `test_server_projects.py`: `test_a_project_only_as_far_as_the_operator_lets_it`

The limits count for each process of the API, and begin anew when it starts. Connections that send nothing are not limited: only the load balancer may reach the API.

## S11: the audit log only grows

The copy is a chain: each file names the code of the one before.

- `test_server_security.py`: `test_s11_the_audit_log_and_the_history_only_grow`
- `test_server_daily.py`: `test_the_copy_grows_by_what_is_new_and_holds_one_customer`, `test_whoever_owns_the_database_cannot_change_the_log_unnoticed`, `test_a_changed_copy_is_noticed`, `test_a_file_of_the_copy_is_never_replaced`
- `test_server_admin.py`: `test_nothing_is_done_without_its_line_in_the_audit_log`

## S12: encrypted on the way and at rest

- `test_server_schema.py`: `test_a_database_on_another_computer_needs_a_checked_connection`
- `test_server_run.py`: `test_the_api_listens_for_others_only_behind_https_and_known_proxies`; `test_server_client.py`: `test_the_sdk_sends_its_key_only_to_a_safe_address`
- `test_server_restore.py`, with PostgreSQL's own backup: `test_a_database_that_was_put_back_does_nothing`, `test_what_the_journal_knows_is_repeated_and_everything_is_held`, `test_after_a_restore_nothing_old_can_be_used_and_no_number_comes_twice`, `test_after_a_restore_only_what_began_later_is_repaired`, `test_what_was_sent_after_the_backup_needs_a_person`, `test_restored_that_did_not_come_to_its_end_is_run_again`
- `test_server_attacks.py`: `test_a_restored_database_does_not_bring_a_used_approval_back`

**Encryption at rest, the backups of the cloud and a failover to a second database were not tried.** Those files switch encryption on too.

## S13: texts that cannot do anything

- `test_server_security.py`: `test_s13_an_invisible_character_is_shown_and_not_carried_out`
- `test_server_attacks.py`: `test_a_server_cannot_clear_the_screen_of_the_approver`, `test_a_server_cannot_push_the_plan_out_of_the_window`
- `test_server_console.py`: `test_whatever_a_name_or_value_is_it_is_text`, `test_an_error_text_is_text_too`, `test_characters_that_do_not_show_are_named`, `test_the_page_may_load_nothing_from_elsewhere`

## S14: test and production are apart

- `test_server_security.py`: `test_s14_a_test_server_uses_the_accounts_on_its_list_and_no_other`, `test_s14_nothing_of_a_test_server_counts_on_another_one`, `test_s14_a_server_that_does_not_know_which_one_it_is_does_not_start`
- `test_server_restore.py`: `test_s14_a_server_whose_parts_belong_together_starts`, `test_s14_no_mix_of_two_servers_starts`, `test_s14_no_command_changes_a_mix_of_two_servers`, `test_the_approval_of_one_server_is_worth_nothing_at_another_one`

## S15: the server cannot approve by itself

An approver signs on their own computer. The worker checks that signature, its own list of approvers, the content of the plan, the time and the journal right before each change. It believes neither the API nor the database.

- `test_server_security.py`: `test_s15_an_approval_that_is_only_written_into_the_database`, `test_s15_an_approver_who_was_added_in_the_database_only`, `test_s15_a_real_signature_for_something_else`, `test_s15_a_plan_that_was_changed_after_the_approval`, `test_s15_a_cancelled_approval_that_was_set_back`, `test_s15_an_approval_is_good_for_one_time`, `test_s15_without_its_journal_or_list_the_worker_writes_nothing_and_the_approval_stands`
- `test_server_client.py`: `test_the_server_cannot_show_one_plan_and_have_another_one_signed`

These five were asked for by name:

| Asked for | Tests in `test_server_security.py` |
|---|---|
| An approval is taken back | `test_an_approval_that_is_taken_back_in_the_middle_of_a_batch`, `test_s15_a_cancelled_approval_that_was_set_back` |
| Something is sent a second time | `test_an_old_approval_that_is_sent_again_changes_nothing`, `test_the_same_request_again_is_the_same_job_and_writes_once` |
| An approval is over | `test_an_approval_that_expires_while_the_job_waits` |
| A worker that fell behind | `test_a_worker_that_was_suspended_sends_nothing_after_it_wakes`, `test_a_worker_that_dies_with_a_request_on_its_way` |
| Customers apart | the three tests of [S1](#s1-customers-cannot-reach-each-other) |

Whoever can change the worker's program, its list **and** its journal can still approve. That two people have to agree to change the list is a rule for the people who run the server. The program notes each change, and does not enforce it.

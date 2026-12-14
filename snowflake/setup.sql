-- snowflake/setup.sql
-- One-time (and safe to re-run) setup of the Snowflake side of the project.
-- Run it in a Snowsight SQL worksheet while signed in as a user who can switch to
-- ACCOUNTADMIN. Run it one statement at a time the first time and read each one.
--
-- Principle: least privilege. Each statement runs as the lowest role that is allowed
-- to do it (see the USE ROLE lines), and the pipeline gets its own role and its own
-- service user, never ACCOUNTADMIN. This file contains no secrets.
--
-- Every object is created with IF NOT EXISTS, so a second run changes nothing.
-- That is what makes this file "infrastructure as code": it, not clicks in a UI, is
-- the source of truth, and a fresh account can be rebuilt from it.

------------------------------------------------------------------------------------
-- 1. Cost guard: a resource monitor (only ACCOUNTADMIN can create one)
------------------------------------------------------------------------------------
-- A credit is Snowflake's billing unit for compute. An X-Small warehouse burns 1
-- credit per hour while running. This monitor caps the project at 20 credits a month:
-- notify at 80%, suspend the warehouse at 100%, kill running queries at 110%.
USE ROLE ACCOUNTADMIN;

CREATE RESOURCE MONITOR IF NOT EXISTS RECON_MONITOR
  WITH CREDIT_QUOTA = 20
       FREQUENCY = MONTHLY
       START_TIMESTAMP = IMMEDIATELY
  TRIGGERS ON 80  PERCENT DO NOTIFY
           ON 100 PERCENT DO SUSPEND
           ON 110 PERCENT DO SUSPEND_IMMEDIATE;

------------------------------------------------------------------------------------
-- 2. Compute: one small warehouse that sleeps when idle
------------------------------------------------------------------------------------
-- A virtual warehouse is the compute that runs queries. Billing happens only while it
-- is running. AUTO_SUSPEND = 60 stops it after 60 idle seconds, AUTO_RESUME wakes it
-- on the next query, and INITIALLY_SUSPENDED means creating it costs nothing.
--
-- WAREHOUSE_TYPE = STANDARD is set on purpose. Without it, this account created an
-- ADAPTIVE warehouse (Snowflake picks the compute per query; no size, no suspend
-- settings), so the first run showed size = null. A STANDARD warehouse has a fixed
-- size, which makes the cost easy to predict: X-Small is 1 credit per hour running.
-- Because of IF NOT EXISTS, changing this line does not alter an existing warehouse:
-- DROP WAREHOUSE RECON_WH first, then re-run this file.
USE ROLE SYSADMIN;

CREATE WAREHOUSE IF NOT EXISTS RECON_WH
  WAREHOUSE_TYPE      = STANDARD
  WAREHOUSE_SIZE      = 'XSMALL'
  AUTO_SUSPEND        = 60
  AUTO_RESUME         = TRUE
  INITIALLY_SUSPENDED = TRUE
  COMMENT = 'Book-vs-custodian recon pipeline. X-Small, suspends after 60s idle.';

-- Attaching a monitor to a warehouse needs ACCOUNTADMIN.
USE ROLE ACCOUNTADMIN;
ALTER WAREHOUSE RECON_WH SET RESOURCE_MONITOR = RECON_MONITOR;

------------------------------------------------------------------------------------
-- 3. Storage layout: one database, one schema per layer (mirrors the Postgres project)
------------------------------------------------------------------------------------
-- raw          landing tables loaded from the Parquet files (append-only history)
-- staging      latest-record views over raw
-- intermediate split-indexed prices, daily book holdings
-- marts        positions, recon, break episodes, KPIs
-- eval         scoring of the cause baseline against the answer key
USE ROLE SYSADMIN;

CREATE DATABASE IF NOT EXISTS RECON;
CREATE SCHEMA IF NOT EXISTS RECON.RAW;
CREATE SCHEMA IF NOT EXISTS RECON.STAGING;
CREATE SCHEMA IF NOT EXISTS RECON.INTERMEDIATE;
CREATE SCHEMA IF NOT EXISTS RECON.MARTS;
CREATE SCHEMA IF NOT EXISTS RECON.EVAL;

------------------------------------------------------------------------------------
-- 4. Access: a role for the pipeline, and a service user that holds only that role
------------------------------------------------------------------------------------
-- A role is a bundle of privileges. Users get roles, never privileges directly.
USE ROLE USERADMIN;

CREATE ROLE IF NOT EXISTS RECON_PIPELINE
  COMMENT = 'Used by the loader and dbt. Owns nothing outside the RECON database.';

-- Granting privileges on objects owned by SYSADMIN needs a role with MANAGE GRANTS.
USE ROLE SECURITYADMIN;

GRANT USAGE ON WAREHOUSE RECON_WH TO ROLE RECON_PIPELINE;

-- TODO(tighten): ALL PRIVILEGES expands to about 90 privileges per schema, far more than
-- dbt and the loader need. It is limited to the five RECON schemas, so the reach is small,
-- but once the pipeline runs on Snowflake, replace it with the short list actually used
-- (USAGE, CREATE TABLE, CREATE VIEW, CREATE STAGE, CREATE FILE FORMAT, and whatever
-- else the runs prove is needed) and log the change in docs/decisions.md.
GRANT USAGE, CREATE SCHEMA ON DATABASE RECON TO ROLE RECON_PIPELINE;
GRANT ALL PRIVILEGES ON SCHEMA RECON.RAW          TO ROLE RECON_PIPELINE;
GRANT ALL PRIVILEGES ON SCHEMA RECON.STAGING      TO ROLE RECON_PIPELINE;
GRANT ALL PRIVILEGES ON SCHEMA RECON.INTERMEDIATE TO ROLE RECON_PIPELINE;
GRANT ALL PRIVILEGES ON SCHEMA RECON.MARTS        TO ROLE RECON_PIPELINE;
GRANT ALL PRIVILEGES ON SCHEMA RECON.EVAL         TO ROLE RECON_PIPELINE;

-- Standard practice: custom roles roll up to SYSADMIN, so an admin can always see and
-- manage objects the pipeline creates.
GRANT ROLE RECON_PIPELINE TO ROLE SYSADMIN;

-- The service user: for programs, not people. TYPE = SERVICE users cannot log in with
-- a password, so they use a key pair (set in step 5) and are exempt from MFA prompts.
-- If your account rejects "TYPE = SERVICE", delete that one line and re-run.
USE ROLE USERADMIN;

CREATE USER IF NOT EXISTS RECON_SVC
  TYPE              = SERVICE
  DEFAULT_ROLE      = RECON_PIPELINE
  DEFAULT_WAREHOUSE = RECON_WH
  DEFAULT_NAMESPACE = RECON.RAW
  COMMENT = 'Service user for the recon pipeline (loader and dbt). Key-pair auth only.';

USE ROLE SECURITYADMIN;
GRANT ROLE RECON_PIPELINE TO USER RECON_SVC;

------------------------------------------------------------------------------------
-- 5. NOT run yet: attach the public key (do this after generating the key pair)
------------------------------------------------------------------------------------
-- Paste only the public key body, with no header/footer lines and no line breaks.
-- The private key never goes in this file, in git, or in Docker.
--
--   USE ROLE SECURITYADMIN;
--   ALTER USER RECON_SVC SET RSA_PUBLIC_KEY = '<public key body here>';

------------------------------------------------------------------------------------
-- 6. Check your work
------------------------------------------------------------------------------------
USE ROLE ACCOUNTADMIN;
SHOW WAREHOUSES LIKE 'RECON_WH';
SHOW RESOURCE MONITORS LIKE 'RECON_MONITOR';
SHOW SCHEMAS IN DATABASE RECON;
SHOW GRANTS TO ROLE RECON_PIPELINE;
SHOW USERS LIKE 'RECON_SVC';

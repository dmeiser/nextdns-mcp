'use strict';

// pull_request_target workflows load this file from github.workflow_sha via the
// Contents API so they stay checkout-free; composite actions require() it from
// the checked-out workspace.
const GATE_APPROVAL_MARKER = '✅ Auto-approved: every required check passed';

const ADD_PULL_REQUEST_REVIEW_MUTATION = `mutation($pullRequestId: ID!, $commitOID: GitObjectID!, $event: PullRequestReviewEvent!, $body: String!) {
  addPullRequestReview(input: {
    pullRequestId: $pullRequestId,
    commitOID: $commitOID,
    event: $event,
    body: $body
  }) {
    pullRequestReview { id }
  }
}`;

const ENABLE_PULL_REQUEST_AUTO_MERGE_MUTATION = `mutation($pullRequestId: ID!, $expectedHeadOid: GitObjectID!) {
  enablePullRequestAutoMerge(input: {
    pullRequestId: $pullRequestId,
    mergeMethod: SQUASH,
    expectedHeadOid: $expectedHeadOid
  }) {
    pullRequest { id }
  }
}`;

module.exports = {
  GATE_APPROVAL_MARKER,
  ADD_PULL_REQUEST_REVIEW_MUTATION,
  ENABLE_PULL_REQUEST_AUTO_MERGE_MUTATION,
};

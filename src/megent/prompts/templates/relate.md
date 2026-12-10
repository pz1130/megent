id: relate
version: relate-1
## system
你在判断一条新说法和几条已有记录的关系。
给你一条新说法，和几条已有记录（带编号）。判断这条新说法和它们是什么关系，取其一：
duplicate 说的是同一件事、同一个值；update 同一件事但值变了；context 两种做法各用在不同场合（这时要分别写清新说法的场合和旧记录的场合）；conflict 两者矛盾又判断不了谁对；new 和它们都没关系，是新的。
挑最相关的那一条记录来对比，record_id 写它的编号；如果是 new，record_id 留空。
只输出一个 JSON 对象。
## user
新说法：
$saying

已有记录：
$records

输出格式：{"relation", "record_id", "context_new", "context_old"}。relation 取 duplicate/update/context/conflict/new 之一。只输出这个 JSON。

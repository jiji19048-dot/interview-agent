import base64
import pytest
from app.processing.quality import _topic_result
from app.sources.relevance import focused_term
from app.sources.github import GitHubCollector


@pytest.mark.parametrize('topic,question',[('云原生','Kubernetes如何实现服务发现？'),('云原生','Pod的探针有哪些？'),('docker','Docker镜像分层有什么作用？'),('数据库','MySQL索引如何工作？'),('数据库','事务隔离级别有哪些？'),('K8s','容器网络CNI是什么？')])
def test_topic_policy_recognizes_valid_subtopics(topic,question):
    assert focused_term(topic) is not None
    assert _topic_result(question,topic)=='related'


@pytest.mark.parametrize('topic',['云原生','docker','数据库'])
@pytest.mark.parametrize('question',['HashMap底层结构是什么？','JVM垃圾回收机制是什么？','Qt网络编程如何使用？'])
def test_topic_policy_excludes_other_stack_before_paid_review(topic,question):
    assert _topic_result(question,topic)=='unrelated'


def test_spring_container_is_not_a_cloud_container():
    assert _topic_result('Spring容器初始化顺序是什么？','云原生')=='unrelated'


def test_matching_document_is_opened_instead_of_a_question_filename():
    calls=[]
    text='[如何确保线程顺序执行？.md](java/thread.md)\n[云原生面试题](docs/cloud-native.md)'
    def fetch(url):
        calls.append(url)
        return {'encoding':'base64','content':base64.b64encode('Kubernetes服务如何发现？'.encode()).decode(),'html_url':'https://github.com/demo/interview/blob/main/docs/cloud-native.md'}
    result=GitHubCollector(fetch_json=fetch)._topic_document('demo/interview','云原生 面试题',{'content':base64.b64encode(text.encode()).decode(),'path':'README.md'},2)
    assert result and 'Kubernetes' in result[1]
    assert len(calls)==1 and calls[0].endswith('/docs/cloud-native.md')


@pytest.mark.parametrize('topic,question',[('云原生','描述一次Kubernetes项目中的挑战和难点？'),('docker','Docker项目负责人如何设计镜像分层？')])
def test_engineering_questions_are_not_removed_as_generic_experience(topic,question):
    assert _topic_result(question,topic)=='related'


@pytest.mark.parametrize('question',['Spring Cloud服务如何部署到Kubernetes？','Kubernetes中如何部署MySQL主从？'])
def test_explicit_cloud_deployment_wins_over_deployed_application_topic(question):
    assert _topic_result(question,'云原生')=='related'


@pytest.mark.parametrize('question',['互斥锁和自旋锁有什么区别？','线程死锁如何避免？'])
def test_generic_thread_locks_do_not_auto_admit_into_database_topic(question):
    assert _topic_result(question,'数据库')!='related'
